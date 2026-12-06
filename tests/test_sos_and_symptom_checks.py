"""Tests for SOS symptom extraction, periodic SOS check-ins, closing call questions, escalation, and mark-cured."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from dischargeloop.models import Appointment, CarePlan, CarePlanTask, DischargeSummary, Escalation, Patient, VoiceCall, utcnow
from dischargeloop.services.appointment_service import book_appointment
from dischargeloop.services.discharge_service import create_discharge_and_generate_plan, get_patient_sos_context
from dischargeloop.services.heykoala_service import generalize_sos_symptoms
from dischargeloop.services.scheduler_service import (
    enqueue_due_calls,
    process_call_outcome,
    trigger_immediate_patient_call,
)


def test_sos_extraction_periodic_checkins_and_privacy_guardrails(test_context):
    client = test_context["client"]
    db = test_context["db"]
    settings = test_context["app"].extensions["settings"]
    pii = test_context["app"].extensions["pii_redactor"]
    router = test_context["app"].extensions["llm_router"]

    with db.session_scope() as s:
        patient = s.scalars(select(Patient)).first()
        summary, plan = create_discharge_and_generate_plan(
            s,
            patient_id=patient.id,
            author_id=patient.assigned_doctor_id,
            settings=settings,
            pii_redactor=pii,
            llm_router=router,
            source_type="form",
            raw_text=(
                "Visit lab in 4 days. "
                "SOS / Warning signs: In case of high fever (>101F), severe pain, wound redness/pus, or vomiting, "
                "call us or visit emergency immediately."
            ),
        )
        extracted_sos = (summary.extracted_json or {}).get("sos_symptoms") or []
        assert any("fever" in item.lower() for item in extracted_sos)
        assert any("pain" in item.lower() for item in extracted_sos)
        # Expect 3 standard tasks + 2 default periodic SOS check-in tasks
        assert len(plan.tasks) == 5
        sos_tasks = [t for t in plan.tasks if t.title.startswith("Periodic Recovery & SOS")]
        assert len(sos_tasks) == 2
        plan_id, patient_id = plan.id, patient.id

    client.post("/login", data={"email": "doc@test.local", "password": "pass123"})

    # Doctor refines SOS symptoms (including sensitive label that must generalize before voice LLM) & interval=3, count=2
    refresh_resp = client.post(
        f"/doctor/care-plans/{plan_id}/sos-refresh",
        data={
            "care_plan_title": "Recovery + SOS Plan",
            "care_plan_summary": "Updated summary",
            "sos_symptoms": "Bilirubin jaundice fever, Worsening incision pain",
            "sos_check_interval_days": "3",
            "sos_checkin_count": "2",
        },
        follow_redirects=False,
    )
    assert refresh_resp.status_code == 302

    # Approve plan -> schedules periodic sos_check_in calls
    approve_resp = client.post(f"/doctor/care-plans/{plan_id}/approve", data={}, follow_redirects=False)
    assert approve_resp.status_code == 302

    with db.session_scope() as s:
        stored_sos, interval = get_patient_sos_context(s, patient_id)
        assert interval == 3
        assert "Bilirubin jaundice fever" in stored_sos
        safe = generalize_sos_symptoms(stored_sos)
        assert safe == ["fever or chills", "new or worsening pain"]
        assert all("bilirubin" not in x.lower() and "jaundice" not in x.lower() for x in safe)

        sos_calls = list(
            s.scalars(
                select(VoiceCall).where(
                    VoiceCall.patient_id == patient_id,
                    VoiceCall.call_purpose == "sos_check_in",
                )
            ).all()
        )
        assert len(sos_calls) == 2
        call_id = sos_calls[0].id
        assert "symptoms getting worse" in sos_calls[0].ai_script.lower()
        assert "bilirubin" not in sos_calls[0].ai_script.lower()

    # Runtime HeyKoala /config webhook includes generalized SOS question at the end + hangup without leaking diagnosis
    cfg_resp = client.post(
        f"/webhooks/heykoala/config?voice_call_id={call_id}",
        json={"room_name": "room-sos-test"},
    )
    assert cfg_resp.status_code == 200
    cfg = cfg_resp.get_json()
    prompt = cfg["system_prompt"]
    assert "symptoms getting worse" in prompt.lower()
    assert "fever or chills" in prompt.lower()
    assert "new or worsening pain" in prompt.lower()
    assert "bilirubin" not in prompt.lower()
    assert "jaundice" not in prompt.lower()
    assert "hangup" in prompt.lower()


def test_closing_symptom_question_escalation_vs_no_false_positive(test_context):
    app = test_context["app"]
    db = test_context["db"]
    settings = app.extensions["settings"]
    pii = app.extensions["pii_redactor"]
    router = app.extensions["llm_router"]

    with db.session_scope() as s:
        patient = s.scalars(select(Patient)).first()
        call_ok = VoiceCall(
            patient_id=patient.id,
            recipient_type="patient",
            to_number=patient.phone,
            from_number="+918031087499",
            sip_trunk_id="ST_test",
            call_purpose="appointment_reminder",
            language="en",
            ai_script="Reminder",
            scheduled_for=utcnow(),
            status="in_progress",
        )
        call_sos = VoiceCall(
            patient_id=patient.id,
            recipient_type="patient",
            to_number=patient.phone,
            from_number="+918031087499",
            sip_trunk_id="ST_test",
            call_purpose="appointment_reminder",
            language="en",
            ai_script="Reminder",
            scheduled_for=utcnow(),
            status="in_progress",
        )
        s.add_all([call_ok, call_sos])
        s.flush()

        # 1. Agent asks closing fever/pain question; patient says NO & confirms -> NO escalation!
        res_ok = process_call_outcome(
            s,
            voice_call=call_ok,
            settings=settings,
            transcript=(
                "Agent: Does Tuesday 10 AM work for your Blood Test?\n"
                "User (Patient): Yes, I confirm Tuesday.\n"
                "Agent: Before we wrap up, are there any symptoms getting worse, like fever or worsening pain?\n"
                "User (Patient): No fever, no pain, I am feeling fine today. Thank you!"
            ),
            llm_router=router,
            pii_redactor=pii,
        )
        assert res_ok.outcome == "confirmed"
        assert s.scalars(select(Escalation).where(Escalation.voice_call_id == call_ok.id)).first() is None

        # 2. Patient confirms first, then at the end answers YES to fever / worsening pain -> escalates urgently!
        res_sos = process_call_outcome(
            s,
            voice_call=call_sos,
            settings=settings,
            transcript=(
                "Agent: Does Tuesday 10 AM work for your Blood Test?\n"
                "User (Patient): Yes, I confirm Tuesday.\n"
                "Agent: Before we wrap up, are there any symptoms getting worse, like fever or pain?\n"
                "User (Patient): Yes, actually I have high fever since morning and worsening pain at home."
            ),
            llm_router=router,
            pii_redactor=pii,
        )
        assert res_sos.outcome in {"needs_human_assistance", "requested_help"}
        esc = s.scalars(select(Escalation).where(Escalation.voice_call_id == call_sos.id)).first()
        assert esc is not None
        assert esc.trigger_type == "sos_symptom_alert"
        assert esc.priority == "critical"
        assert s.get(Patient, patient.id).status == "escalated"


def test_mark_patient_cured_stops_calls_tasks_appointments_and_escalations(test_context):
    client = test_context["client"]
    db = test_context["db"]
    redis_store = test_context["redis"]
    koala = test_context["koala"]
    app = test_context["app"]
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
            raw_text="In case of fever or pain call us immediately. Lab test day 4.",
        )
        # Create future appointment, approved care plan calls, and open escalation
        from dischargeloop.services.discharge_service import approve_care_plan
        from dischargeloop.services.escalation_service import create_escalation
        from dischargeloop.services.mcp_tools import tool_check_available_slots

        approve_care_plan(
            s,
            care_plan_id=plan.id,
            approver_id=patient.assigned_doctor_id,
            settings=settings,
            redis_store=redis_store,
        )
        slots = tool_check_available_slots(s, appointment_type="doctor", limit=2)
        appt = book_appointment(
            s,
            patient_id=patient.id,
            appointment_type="doctor",
            slot_id=slots[0]["id"],
            booking_source="manual",
        )
        esc = create_escalation(
            s,
            patient_id=patient.id,
            trigger_type="sos_symptom_alert",
            context_text="Mild fever checked earlier.",
            default_pending_action="Follow up",
        )
        patient_id, plan_id, appt_id, esc_id = patient.id, plan.id, appt.id, esc.id

    client.post("/login", data={"email": "doc@test.local", "password": "pass123"})

    detail_before = client.get(f"/patients/{patient_id}").get_data(as_text=True)
    assert "Mark as Done / Cured" in detail_before

    resp = client.post(f"/patients/{patient_id}/mark-cured", data={}, follow_redirects=False)
    assert resp.status_code == 302

    with db.session_scope() as s:
        p = s.get(Patient, patient_id)
        assert p.status == "cured"
        assert s.get(CarePlan, plan_id).status == "completed"
        assert s.get(Appointment, appt_id).status == "cancelled"
        assert s.get(Escalation, esc_id).status == "resolved"
        active_calls = list(
            s.scalars(
                select(VoiceCall).where(
                    VoiceCall.patient_id == patient_id,
                    VoiceCall.status.in_(["scheduled", "queued", "retry_scheduled"]),
                )
            ).all()
        )
        assert active_calls == []
        # Even due calls / Call Now / scheduler enqueue must NOT dial a cured patient
        assert enqueue_due_calls(s, redis_store=redis_store) == 0
        with pytest.raises(ValueError, match="cured"):
            trigger_immediate_patient_call(
                s,
                patient=p,
                settings=settings,
                heykoala_client=koala,
            )

    # Inbound /webhooks/heykoala/config also rejects cured patient monitoring cleanly
    cfg = client.post(
        "/webhooks/heykoala/config",
        json={"phone_number": "+919876543210"},
    ).get_json()
    assert cfg["allow"] is False

    # Detail page reflects stopped state and Reactivate restores active status
    detail_after = client.get(f"/patients/{patient_id}").get_data(as_text=True)
    assert "Monitoring Stopped" in detail_after
    assert "Reactivate" in detail_after

    react_resp = client.post(f"/patients/{patient_id}/reactivate", data={}, follow_redirects=False)
    assert react_resp.status_code == 302
    with db.session_scope() as s:
        assert s.get(Patient, patient_id).status == "active"
