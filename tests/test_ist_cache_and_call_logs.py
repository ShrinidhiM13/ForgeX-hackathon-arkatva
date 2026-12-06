"""Tests for IST conversions, User/Agent transcript formatting, call event logs, sync, and Redis caching."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from dischargeloop.models import AppointmentSlot, CallAttempt, Patient, VoiceCall, utcnow
from dischargeloop.services.appointment_service import book_appointment
from dischargeloop.services.heykoala_service import format_call_transcript
from dischargeloop.timezone import format_ist, format_ist_date, format_ist_short, ist_input_to_utc


def test_ist_timezone_conversions_and_formatting():
    # Naive HTML datetime-local input in IST (10:30 AM) -> 05:00 UTC naive
    utc_dt = ist_input_to_utc("2026-12-06T10:30")
    assert utc_dt == datetime(2026, 12, 6, 5, 0)

    # ISO string with Z suffix -> same UTC naive
    assert ist_input_to_utc("2026-12-06T05:00:00Z") == datetime(2026, 12, 6, 5, 0)

    assert format_ist(utc_dt) == "06 Dec 2026, 10:30 AM IST"
    assert format_ist_short("2026-12-06T05:00:00") == "06 Dec, 10:30 AM IST"
    assert format_ist_date(date(2026, 12, 6)) == "06 Dec 2026"
    assert format_ist_date(None) == "—"


def test_format_call_transcript_labels_user_and_agent_with_ist():
    raw = (
        "[04:30:10] AGENT: Namaste, this is DischargeLoop Care Assistant.\n"
        "[04:30:22] USER: Yes, I took my morning tablets and confirmed my visit."
    )
    formatted = format_call_transcript(raw)
    lines = formatted.splitlines()
    assert len(lines) == 2
    assert "[10:00:10 AM IST] Agent: Namaste, this is DischargeLoop Care Assistant." == lines[0]
    assert "[10:00:22 AM IST] User (Patient): Yes, I took my morning tablets and confirmed my visit." == lines[1]
    # Idempotent if run twice
    assert format_call_transcript(formatted) == formatted


def test_intermediate_call_events_and_sync_endpoint(test_context, monkeypatch):
    client = test_context["client"]
    db = test_context["db"]
    koala = test_context["koala"]

    # Login as admin
    login_resp = client.post(
        "/login",
        data={"email": "admin@test.local", "password": "pass123"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 302

    with db.session_scope() as s:
        patient = s.scalars(select(Patient)).first()
        vc = VoiceCall(
            patient_id=patient.id,
            recipient_type="patient",
            to_number=patient.phone,
            from_number="+918031087499",
            sip_trunk_id="ST_test",
            call_purpose="follow_up",
            language="en",
            ai_script="Reminder check-in",
            scheduled_for=utcnow(),
            status="in_progress",
            attempt_count=1,
            max_retries=2,
            room_name="room-sync-ist-1",
            sip_call_id="sip-sync-1",
        )
        s.add(vc)
        s.flush()
        s.add(
            CallAttempt(
                voice_call_id=vc.id,
                attempt_number=1,
                room_name="room-sync-ist-1",
                sip_call_id="sip-sync-1",
                status="initiated",
                raw_payload={"dispatched": True},
            )
        )
        vc_id = vc.id
        patient_id = patient.id

    # 1. Intermediate webhook event is logged without marking call missed/completed
    ev_resp = client.post(
        "/webhooks/heykoala/events",
        json={
            "event_type": "room_started",
            "room_name": "room-sync-ist-1",
            "status": "in_progress",
        },
    )
    assert ev_resp.status_code == 200
    ev_json = ev_resp.get_json()
    assert ev_json["ack"] == "room_started"
    assert ev_json["status"] == "in_progress"

    with db.session_scope() as s:
        attempt = s.scalars(select(CallAttempt).where(CallAttempt.voice_call_id == vc_id)).first()
        assert len(attempt.raw_payload.get("events", [])) == 1

    # 2. Mock HeyKoala /recordings + presigned transcript text fetch for POST /calls/<id>/sync
    monkeypatch.setattr(
        koala,
        "get_recordings",
        lambda room: {
            "room_name": room,
            "recording_url": f"https://example.test/audio/{room}.mp3",
            "transcript_url": f"https://example.test/tx/{room}.txt",
        },
    )
    monkeypatch.setattr(
        "requests.get",
        lambda url, timeout=10: SimpleNamespace(
            ok=True,
            text="[05:15:00] AGENT: Are you comfortable with your recovery?\n[05:15:10] USER: Yes, I confirm my schedule.",
        ),
    )

    sync_resp = client.post(f"/api/calls/{vc_id}/sync")
    assert sync_resp.status_code == 200
    sync_data = sync_resp.get_json()
    assert sync_data["status"] == "completed"
    assert sync_data["outcome"] == "confirmed"
    assert "Agent:" in sync_data["transcript"]
    assert "User (Patient):" in sync_data["transcript"]
    assert sync_data["recording_url"] == "https://example.test/audio/room-sync-ist-1.mp3"

    # 3. Verify calls log page and patient detail render IST, audio player, and attempt logs
    calls_html = client.get("/calls").get_data(as_text=True)
    assert "Agent:" in calls_html
    assert "User (Patient):" in calls_html
    assert "room-sync-ist-1.mp3" in calls_html
    assert "room_started" in calls_html

    detail_html = client.get(f"/patients/{patient_id}").get_data(as_text=True)
    assert "User (Patient):" in detail_html
    assert "IST" in detail_html


def test_duplicate_same_slot_booking_rejected_and_redis_cache_invalidates(test_context):
    client = test_context["client"]
    db = test_context["db"]
    redis_store = test_context["redis"]

    with db.session_scope() as s:
        patient = s.scalars(select(Patient)).first()
        slot = s.scalars(select(AppointmentSlot)).first()
        book_appointment(s, patient_id=patient.id, appointment_type=slot.slot_type, slot_id=slot.id)
        with pytest.raises(ValueError, match="already has an active"):
            book_appointment(s, patient_id=patient.id, appointment_type=slot.slot_type, slot_id=slot.id)
        patient_id = patient.id

    # Login and warm caches
    client.post("/login", data={"email": "admin@test.local", "password": "pass123"})
    assert client.get("/admin/dashboard").status_code == 200
    assert client.get(f"/patients/{patient_id}").status_code == 200

    # All cached keys strictly adhere to cache:* ACL prefix
    cache_keys = [k for k in redis_store._memory_kv if k.startswith("cache:")]
    assert "cache:dash:admin" in cache_keys
    assert f"cache:patient:detail:{patient_id}" in cache_keys

    # Mutate via caregiver creation -> verifies cache invalidation & fresh data render immediately
    cg_resp = client.post(
        f"/patients/{patient_id}/caregivers",
        data={"full_name": "Vikram Mehta", "phone": "+919822223333", "relationship": "Brother"},
        follow_redirects=False,
    )
    assert cg_resp.status_code == 302
    assert f"cache:patient:detail:{patient_id}" not in redis_store._memory_kv

    fresh_detail = client.get(f"/patients/{patient_id}").get_data(as_text=True)
    assert "Vikram Mehta" in fresh_detail
