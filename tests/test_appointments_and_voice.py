"""Tests for appointment booking, HeyKoala webhooks, automatic voice rescheduling, and MCP tools."""

from __future__ import annotations

from sqlalchemy import select

from dischargeloop.models import Appointment, AppointmentSlot, Escalation, Patient, VoiceCall, utcnow
from dischargeloop.services.appointment_service import book_appointment
from dischargeloop.services.mcp_tools import tool_check_available_slots


def test_heykoala_webhooks_voice_reschedule_and_help_escalation(test_context):
    client = test_context["client"]
    db = test_context["db"]

    with db.session_scope() as s:
        patient = s.scalars(select(Patient)).first()
        slots = tool_check_available_slots(s, appointment_type="doctor", limit=5)
        assert len(slots) >= 1

        # Add a second doctor slot for rescheduling
        first_slot = s.get(AppointmentSlot, slots[0]["id"])
        alt_slot = AppointmentSlot(
            slot_type="doctor",
            provider_id=first_slot.provider_id,
            provider_name=first_slot.provider_name,
            location="OPD Room 305",
            slot_start=first_slot.slot_start.replace(hour=16),
            slot_end=first_slot.slot_end.replace(hour=16, minute=30),
            capacity=2,
            booked_count=0,
            is_available=True,
        )
        s.add(alt_slot)
        s.flush()

        appt = book_appointment(
            s,
            patient_id=patient.id,
            appointment_type="doctor",
            slot_id=first_slot.id,
            booking_source="manual",
        )
        vc = VoiceCall(
            patient_id=patient.id,
            appointment_id=appt.id,
            recipient_type="patient",
            to_number=patient.phone,
            from_number="+918031087499",
            sip_trunk_id="ST_hcrgU6zDM4Au",
            call_purpose="appointment_reminder",
            language="en",
            ai_script="Reminder for your doctor visit.",
            scheduled_for=utcnow(),
            status="in_progress",
            room_name="room-voice-test",
        )
        s.add(vc)
        s.flush()
        vc_id, appt_id, alt_slot_id, patient_id = vc.id, appt.id, alt_slot.id, patient.id

    # 1. HeyKoala config webhook returns English config & tools
    cfg_resp = client.post(
        f"/webhooks/heykoala/config?voice_call_id={vc_id}",
        json={"room_name": "room-voice-test", "phone_number": "+919876543210", "metadata": {}},
    )
    assert cfg_resp.status_code == 200
    cfg = cfg_resp.get_json()
    assert cfg["allow"] is True
    assert cfg["language"] == "en"
    assert cfg["model_type"] == "standard"
    assert cfg["stt_config"]["provider"] == "deepgram"
    assert cfg["stt_config"]["config"]["language"] == "en-IN"
    assert cfg["llm_config"]["provider"] == "openai"
    assert cfg["tts_config"]["provider"] == "sarvam"
    assert cfg["tts_config"]["config"]["target_language_code"] == "en-IN"
    assert "call_event_webhook" in cfg

    # 2. Voice agent invokes reschedule tool
    resched_resp = client.post(
        "/webhooks/heykoala/tools/reschedule-slot",
        json={"appointment_id": appt_id, "new_slot_id": alt_slot_id, "reason": "Evening works better"},
    )
    assert resched_resp.status_code == 200
    assert resched_resp.get_json()["appointment"]["status"] == "rescheduled"

    # 3. Call event webhook detects requested_help transcript and creates nurse escalation
    ev_resp = client.post(
        "/webhooks/heykoala/events",
        json={
            "room_name": "room-voice-test",
            "transcript": "Thank you, also I have incision pain and need help from a nurse.",
        },
    )
    assert ev_resp.status_code == 200
    ev_data = ev_resp.get_json()
    assert ev_data["outcome"] == "requested_help"

    with db.session_scope() as s:
        esc = s.scalars(select(Escalation).where(Escalation.patient_id == patient_id)).first()
        assert esc is not None
        assert esc.trigger_type == "patient_help_request"
        assert s.get(Appointment, appt_id).status == "rescheduled"
