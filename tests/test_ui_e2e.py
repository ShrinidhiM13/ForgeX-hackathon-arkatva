"""End-to-end UI route tests covering Admin, Doctor PDF upload + approval, Nurse, and Patient detail."""

from __future__ import annotations

import io

import fitz
from sqlalchemy import select

from dischargeloop.models import CarePlan, Patient, VoiceCall


def _make_sample_pdf_bytes(text: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def test_doctor_pdf_upload_approval_and_dashboards(test_context):
    client = test_context["client"]
    db = test_context["db"]

    with db.session_scope() as s:
        patient_id = s.scalars(select(Patient)).first().id

    # Admin updates retry policy and adds slot
    client.post("/login", data={"email": "admin@test.local", "password": "pass123"})
    r_retry = client.post(
        "/admin/settings/retries",
        data={"max_call_retries": "4", "retry_interval_minutes": "20"},
        follow_redirects=True,
    )
    assert r_retry.status_code == 200
    assert b"max 4 retries" in r_retry.data

    # Doctor uploads PDF discharge summary; confirm technical fallback checkbox & TPA are omitted
    client.post("/login", data={"email": "doc@test.local", "password": "pass123"})
    new_disch_html = client.get("/doctor/discharge/new").get_data(as_text=True)
    assert "allow_opus" not in new_disch_html
    assert "Claude Opus" not in new_disch_html

    pdf_bytes = _make_sample_pdf_bytes(
        "Patient Name: Rohan Mehta\nPhone: +919876543210\n"
        "Discharge Plan: Dressing in 2 days, CBC lab in 4 days, Follow-up in 7 days."
    )
    r_upload = client.post(
        "/doctor/discharge/new",
        data={
            "patient_id": str(patient_id),
            "notes": "Post-op recovery stable",
            "pdf_file": (io.BytesIO(pdf_bytes), "discharge.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert r_upload.status_code == 200
    assert b"Review AI Care Plan" in r_upload.data

    with db.session_scope() as s:
        plan = s.scalars(select(CarePlan).order_by(CarePlan.id.desc())).first()
        assert plan is not None
        plan_id = plan.id

    # Doctor approves care plan -> schedules calls -> redirects to patient detail
    r_approve = client.post(
        f"/doctor/care-plans/{plan_id}/approve",
        data={},
        follow_redirects=True,
    )
    assert r_approve.status_code == 200
    assert b"Patient Care Timeline" in r_approve.data

    with db.session_scope() as s:
        calls = list(s.scalars(select(VoiceCall).where(VoiceCall.patient_id == patient_id)).all())
        assert len(calls) == 3

    # Verify Quick Demo Login buttons render on /login
    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert b"Quick Demo Login" in login_page.data
    assert b"admin@dischargeloop.local" in login_page.data
    assert b"doctor@dischargeloop.local" in login_page.data
    assert b"nurse@dischargeloop.local" in login_page.data

    # Nurse views dashboard, calls list, appointments, and escalations (including Call Now button)
    client.post("/login", data={"email": "nurse@test.local", "password": "pass123"})
    nurse_dash = client.get("/nurse/dashboard")
    assert nurse_dash.status_code == 200
    assert b"Call Now" in nurse_dash.data
    assert client.get("/patients").status_code == 200
    assert b"Call Now" in client.get("/patients").data
    assert client.get(f"/patients/{patient_id}").status_code == 200
    detail_html = client.get(f"/patients/{patient_id}").get_data(as_text=True)
    assert "Call Now" in detail_html
    assert "TPA Document Tracking" not in detail_html
    assert "add-caregiver-drawer" in detail_html
    assert "book-appointment-drawer" in detail_html
    assert client.get("/calls").status_code == 200
    assert client.get("/appointments").status_code == 200
    assert client.get("/nurse/escalations").status_code == 200

    # Trigger Call Now from UI and REST API with +916364749168
    r_call_ui = client.post(
        f"/patients/{patient_id}/call-now",
        data={"phone_number": "+916364749168"},
        follow_redirects=True,
    )
    assert r_call_ui.status_code == 200
    assert b"+916364749168" in r_call_ui.data

    r_call_api = client.post(
        f"/api/patients/{patient_id}/call-now",
        json={"phone_number": "+916364749168"},
    )
    assert r_call_api.status_code == 200
    assert r_call_api.get_json()["to_number"] == "+916364749168"
    assert test_context["koala"].calls[-1]["phone_numbers"] == ["+916364749168"]


def test_landing_page_and_static_assets(test_context):
    client = test_context["client"]

    # Unauthenticated visitor sees Stitch landing page at / and /overview
    for path in ("/", "/overview"):
        resp = client.get(path)
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "DischargeLoop" in html
        assert "Better Care Doesn't End at Discharge." in html
        assert 'id="platform"' in html
        assert 'id="features"' in html
        assert 'id="how-it-works"' in html
        assert 'id="for-hospitals"' in html
        assert 'id="demo-request"' in html
        assert "Request a Demo" in html
        assert "Sign In" in html
        assert "hero_care_consultation.jpg" in html
        assert "hero-care-team.webp" not in html

    # Sign-in page uses Stitch split-screen layout with clinical team photography and Quick Demo Login
    login_html = client.get("/login").get_data(as_text=True)
    assert "Sign in to your care portal" in login_html
    assert "login_clinical_team.jpg" in login_html
    assert "Quick Demo Login" in login_html

    # Static theme CSS (for product UI) and Stitch assets resolve with 200
    assert client.get("/static/css/theme.css").status_code == 200
    for img in ("hero_care_consultation.jpg", "login_clinical_team.jpg"):
        r_img = client.get(f"/static/images/{img}")
        assert r_img.status_code == 200
        assert len(r_img.data) > 1000

