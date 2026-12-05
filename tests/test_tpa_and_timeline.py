"""Tests for TPA document tracking, Patient Care Timeline API, and MCP tool registration."""

from __future__ import annotations

from sqlalchemy import select

from dischargeloop.models import Patient


def test_tpa_tracking_timeline_and_mcp_endpoint(test_context):
    client = test_context["client"]
    db = test_context["db"]

    with db.session_scope() as s:
        patient_id = s.scalars(select(Patient)).first().id

    # Login as doctor
    client.post("/login", data={"email": "doc@test.local", "password": "pass123"})

    # Create TPA document via portal POST
    resp = client.post(
        f"/patients/{patient_id}/tpa",
        data={
            "document_name": "Pre-Authorization Form",
            "document_type": "Insurance Claim",
            "tpa_provider": "MediAssist",
            "claim_reference": "CLM-9001",
            "status": "pending",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200

    # Verify TPA REST API lists document
    tpa_list = client.get("/api/tpa-documents").get_json()["tpa_documents"]
    assert len(tpa_list) == 1
    doc_id = tpa_list[0]["id"]
    assert tpa_list[0]["status"] == "pending"

    # Advance TPA document to completed
    client.post(f"/tpa/{doc_id}/status", data={"status": "completed"})
    tpa_after = client.get("/api/tpa-documents").get_json()["tpa_documents"]
    assert tpa_after[0]["status"] == "completed"

    # Verify chronological Patient Care Timeline API captured events
    timeline = client.get(f"/api/patients/{patient_id}/timeline").get_json()["events"]
    assert any(ev["event_type"] == "tpa_updated" for ev in timeline)

    # Verify MCP tools endpoint exposes registered tools
    mcp_resp = client.get("/api/mcp/tools").get_json()
    assert set(["check_slots", "book_slot", "reschedule_slot", "get_care_plan", "redact_pii"]).issubset(
        set(mcp_resp["tools"])
    )
