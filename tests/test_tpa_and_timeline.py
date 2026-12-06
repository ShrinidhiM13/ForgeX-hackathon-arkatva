"""Tests for Patient Care Timeline API, removed TPA routes, and MCP tool registration."""

from __future__ import annotations

from sqlalchemy import select

from dischargeloop.models import AppointmentSlot, Patient


def test_timeline_mcp_endpoint_and_tpa_removed(test_context):
    client = test_context["client"]
    db = test_context["db"]

    with db.session_scope() as s:
        patient_id = s.scalars(select(Patient)).first().id
        slot_id = s.scalars(select(AppointmentSlot)).first().id

    # Login as doctor
    client.post("/login", data={"email": "doc@test.local", "password": "pass123"})

    # Verify TPA tracking endpoints are completely removed
    assert client.get("/api/tpa-documents").status_code == 404
    assert client.post(f"/patients/{patient_id}/tpa", data={"document_name": "Test"}).status_code == 404

    # Book an appointment to verify timeline logging without TPA
    resp = client.post(
        "/api/appointments",
        json={"patient_id": patient_id, "appointment_type": "doctor", "slot_id": slot_id},
    )
    assert resp.status_code == 201

    # Verify chronological Patient Care Timeline API captured the booking event
    timeline = client.get(f"/api/patients/{patient_id}/timeline").get_json()["events"]
    assert any(ev["event_type"] == "appointment_booked" for ev in timeline)

    # Verify MCP tools endpoint exposes registered tools
    mcp_resp = client.get("/api/mcp/tools").get_json()
    assert {"check_slots", "book_slot", "reschedule_slot", "get_care_plan", "redact_pii"}.issubset(
        set(mcp_resp["tools"])
    )
