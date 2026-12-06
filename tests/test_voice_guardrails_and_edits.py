"""Tests for voice privacy guardrails, generalized test categories, inbound calls, hangup/empathy prompts, care-plan edits, and call schedule edits."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from dischargeloop.models import CarePlan, CarePlanTask, Patient, VoiceCall, utcnow
from dischargeloop.services.discharge_service import create_discharge_and_generate_plan
from dischargeloop.timezone import format_ist


def test_voice_agent_enforces_privacy_guardrails_generalizes_tests_and_has_empathy_hangup(test_context):
    client = test_context["client"]
    db = test_context["db"]

    with db.session_scope() as s:
        p = Patient(
            mrn="MRN-SECRET-777",
            full_name="Anish Verma",
            phone="+919900112233",
            primary_diagnosis="Acute Hepatocellular Jaundice",
            assigned_doctor_id=2,
            assigned_nurse_id=3,
            status="active",
        )
        s.add(p)
        s.flush()
        blood_task = CarePlanTask(
            care_plan_id=1,
            patient_id=p.id,
            task_type="lab_test",
            title="Repeat Liver Function Test (Total/Direct Bilirubin, SGOT, SGPT, ALP)",
            description="Fasting sample",
            due_at=utcnow() + timedelta(days=2),
            reminder_hours_before=24,
            requires_call=True,
            approval_status="approved",
            status="scheduled",
        )
        # Attach via dummy care plan
        from dischargeloop.models import DischargeSummary

        ds = DischargeSummary(patient_id=p.id, source_type="form", raw_text="Follow up", approval_status="approved")
        s.add(ds)
        s.flush()
        cp = CarePlan(patient_id=p.id, discharge_summary_id=ds.id, title="Follow-Up", status="approved")
        s.add(cp)
        s.flush()
        blood_task.care_plan_id = cp.id
        s.add(blood_task)
        s.flush()

        vc = VoiceCall(
            patient_id=p.id,
            care_plan_task_id=blood_task.id,
            recipient_type="patient",
            to_number=p.phone,
            from_number="+918031087499",
            sip_trunk_id="ST_test",
            call_purpose="lab_reminder",
            language="en",
            scheduled_for=utcnow(),
            status="in_progress",
            room_name="room-privacy-1",
        )
        s.add(vc)
        s.flush()
        vc_id = vc.id
        pid = p.id

    resp = client.post(
        f"/webhooks/heykoala/config?voice_call_id={vc_id}",
        json={"room_name": "room-privacy-1", "phone_number": "+919900112233", "metadata": {}},
    )
    assert resp.status_code == 200
    cfg = resp.get_json()
    assert cfg["allow"] is True

    sys_prompt = cfg["system_prompt"]
    first_msg = cfg["first_message"]
    combined = sys_prompt + "\n" + first_msg

    # Must include only Patient Name, Patient ID, and generalized category
    assert "Anish Verma" in combined
    assert f"Patient ID: {pid}" in sys_prompt
    assert "Blood Test" in combined

    # Must NOT leak exact diagnosis, exact test panel, or MRN
    for forbidden in ("Jaundice", "Bilirubin", "SGOT", "SGPT", "Liver Function Test", "MRN-SECRET-777"):
        assert forbidden not in combined, f"Sensitive term leaked to voice prompt: {forbidden}"

    # Must enforce automatic hangup, "anything else" check, KMC Hospital Mangalore branding, and closing farewell
    assert "kmc hospital, mangalore" in first_msg.lower()
    assert "kmc hospital, mangalore" in sys_prompt.lower()
    assert "hangup" in sys_prompt.lower()
    assert "anything else i can help you with" in sys_prompt.lower()
    assert "take care, recover fast, thank you" in sys_prompt.lower()
    assert "get well soon" in sys_prompt.lower()


def test_inbound_call_check_in_authenticates_by_caller_phone(test_context):
    client = test_context["client"]
    db = test_context["db"]

    with db.session_scope() as s:
        patient = s.scalars(select(Patient)).first()
        # Simulate incoming call matching last 10 digits without country prefix
        caller_digits = patient.phone.replace("+91", "")
        patient_id = patient.id

    # Unknown number is cleanly rejected
    rej = client.post(
        "/webhooks/heykoala/config",
        json={"room_name": "inb-unknown", "phone_number": "+910000000001"},
    )
    assert rej.status_code == 200
    assert rej.get_json()["allow"] is False

    # Registered patient caller gets warm inbound checking session
    ok = client.post(
        "/webhooks/heykoala/config",
        json={"room_name": "inb-patient-1", "phone_number": caller_digits},
    )
    assert ok.status_code == 200
    cfg = ok.get_json()
    assert cfg["allow"] is True
    assert cfg["metadata"]["direction"] == "inbound"
    assert cfg["metadata"]["patient_id"] == patient_id
    assert "Inbound Patient Checking Call" in cfg["system_prompt"]
    assert "thank you so much for calling" in cfg["first_message"].lower()

    with db.session_scope() as s:
        inb_call = s.scalars(select(VoiceCall).where(VoiceCall.room_name == "inb-patient-1")).first()
        assert inb_call is not None
        assert inb_call.call_purpose == "inbound_check_in"
        assert inb_call.status == "in_progress"


def test_no_medication_extraction_and_pre_approval_care_plan_plus_call_editing(test_context):
    client = test_context["client"]
    db = test_context["db"]
    settings = test_context["app"].extensions["settings"]
    pii = test_context["app"].extensions["pii_redactor"]
    router = test_context["app"].extensions["llm_router"]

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
            raw_text="Continue antibiotics and visit lab in 4 days.",
        )
        # Even though mock returns Amoxicillin in medications, DischargeLoop strictly ignores medications
        assert plan.medications_json == []
        plan_id = plan.id
        first_task_id = plan.tasks[0].id
        patient_id = patient.id

    client.post("/login", data={"email": "doc@test.local", "password": "pass123"})

    # Doctor views review page -> no Extracted Medications section
    review_html = client.get(f"/doctor/care-plans/{plan_id}").get_data(as_text=True)
    assert "Extracted Medications" not in review_html
    assert "Save Draft Changes" in review_html

    # Doctor edits draft title & first task before approval
    edit_resp = client.post(
        f"/doctor/care-plans/{plan_id}/edit",
        data={
            "care_plan_title": "Edited Recovery Schedule",
            "care_plan_summary": "Updated clinical follow-up note",
            f"task_type_{first_task_id}": "lab_test",
            f"task_title_{first_task_id}": "CBC Liver Bilirubin Follow-Up",
            f"task_desc_{first_task_id}": "Fasting lab wing",
            f"task_due_{first_task_id}": "2026-12-10T10:30",
            f"task_reminder_{first_task_id}": "12",
            f"task_requires_call_{first_task_id}": "1",
        },
        follow_redirects=False,
    )
    assert edit_resp.status_code == 302

    # Doctor adds a custom follow-up task
    add_resp = client.post(
        f"/doctor/care-plans/{plan_id}/tasks/add",
        data={
            "task_type": "appointment",
            "title": "Consultant Review",
            "due_at": "2026-12-12T15:00",
            "description": "OPD 202",
            "reminder_hours_before": "24",
            "requires_call": "1",
        },
        follow_redirects=False,
    )
    assert add_resp.status_code == 302

    with db.session_scope() as s:
        p_ref = s.get(CarePlan, plan_id)
        assert p_ref.title == "Edited Recovery Schedule"
        assert p_ref.status == "draft"
        assert len(p_ref.tasks) == 4
        edited_t = s.get(CarePlanTask, first_task_id)
        assert edited_t.title == "CBC Liver Bilirubin Follow-Up"
        assert edited_t.reminder_hours_before == 12
        assert format_ist(edited_t.due_at) == "10 Dec 2026, 10:30 AM IST"

    # Doctor approves plan & inspects scheduled calls
    client.post(f"/doctor/care-plans/{plan_id}/approve", data={}, follow_redirects=False)

    with db.session_scope() as s:
        call = s.scalars(
            select(VoiceCall).where(VoiceCall.care_plan_task_id == first_task_id)
        ).first()
        assert call is not None
        # 10 Dec 10:30 AM IST minus 12h = 09 Dec 10:30 PM IST
        assert format_ist(call.scheduled_for) == "09 Dec 2026, 10:30 PM IST"
        call_id = call.id

    # Doctor/Nurse edits the scheduled call time & recipient phone cleanly
    call_edit = client.post(
        f"/calls/{call_id}/edit",
        data={
            "scheduled_for": "2026-12-09T18:15",
            "to_number": "+919811112222",
            "recipient_type": "caregiver",
            "call_purpose": "lab_reminder",
            "max_retries": "5",
            "ai_script": "",
        },
        follow_redirects=False,
    )
    assert call_edit.status_code == 302

    with db.session_scope() as s:
        updated_call = s.get(VoiceCall, call_id)
        assert format_ist(updated_call.scheduled_for) == "09 Dec 2026, 06:15 PM IST"
        assert updated_call.to_number == "+919811112222"
        assert updated_call.recipient_type == "caregiver"
        assert updated_call.max_retries == 5
        # Auto-regenerated generalized greeting must NOT expose diagnosis or panel details
        assert "Blood Test" in updated_call.ai_script
        assert "Bilirubin" not in updated_call.ai_script

    calls_html = client.get("/calls").get_data(as_text=True)
    assert "09 Dec 2026, 06:15 PM IST" in calls_html
    assert "Edit Call" in calls_html
    assert "edit-call-drawer" in calls_html

    detail_html = client.get(f"/patients/{patient_id}").get_data(as_text=True)
    assert "Scheduled: 09 Dec 2026, 06:15 PM IST" in detail_html
    assert "edit-call-drawer" in detail_html


def test_inbound_sip_uri_does_not_hijack_outbound_and_admin_configures_inbound(test_context):
    client = test_context["client"]
    db = test_context["db"]
    koala = test_context["koala"]

    with db.session_scope() as s:
        patient = s.scalars(select(Patient)).first()
        # Create BOTH a stale in_progress outbound call AND a future scheduled outbound call
        stale = VoiceCall(
            patient_id=patient.id,
            recipient_type="patient",
            to_number=patient.phone,
            from_number="+918031087499",
            sip_trunk_id="ST_test",
            call_purpose="follow_up",
            language="en",
            scheduled_for=utcnow(),
            status="in_progress",
            room_name="outbound-old-room-123",
        )
        future = VoiceCall(
            patient_id=patient.id,
            recipient_type="patient",
            to_number=patient.phone,
            from_number="+918031087499",
            sip_trunk_id="ST_test",
            call_purpose="appointment_reminder",
            language="en",
            scheduled_for=utcnow(),
            status="scheduled",
        )
        s.add_all([stale, future])
        s.flush()
        stale_id, future_id, pid = stale.id, future.id, patient.id

    # Inbound SIP call with SIP URI & non-inbound room prefix must NOT match stale or future outbound calls
    cfg_resp = client.post(
        "/webhooks/heykoala/config",
        json={
            "room_name": "call-_+919876543210_sip_abc",
            "phone_number": "sip:919876543210@10.20.30.40:5060",
            "metadata": {},
        },
    )
    assert cfg_resp.status_code == 200
    cfg = cfg_resp.get_json()
    assert cfg["allow"] is True
    assert cfg["metadata"]["direction"] == "inbound"
    assert cfg["metadata"]["patient_id"] == pid
    assert cfg["metadata"]["voice_call_id"] not in {stale_id, future_id}

    # Admin configures -> updates -> deletes HeyKoala inbound SIP trunk
    client.post("/login", data={"email": "admin@test.local", "password": "pass123"})
    c1 = client.post(
        "/admin/inbound/configure",
        data={
            "phone_number": "+918031087499",
            "provider": "piopiy-unlimited",
            "webhook_url": "https://dischargeloop.vercel.app/webhooks/heykoala/config",
            "noise_cancellation": "1",
        },
        follow_redirects=False,
    )
    assert c1.status_code == 302
    assert koala.inbound_configs[-1]["action"] == "configure"
    # Piopiy must omit leading '+'
    assert koala.inbound_configs[-1]["phone_number"] == "918031087499"

    c2 = client.post(
        "/admin/inbound/configure",
        data={
            "phone_number": "+918031087499",
            "provider": "plivo",
            "webhook_url": "https://dischargeloop.vercel.app/webhooks/heykoala/config",
            "noise_cancellation": "1",
        },
        follow_redirects=False,
    )
    assert c2.status_code == 302
    assert koala.inbound_configs[-1]["action"] == "update"

    c3 = client.post("/admin/inbound/delete", data={}, follow_redirects=False)
    assert c3.status_code == 302
    assert len(koala.inbound_deletes) == 1

