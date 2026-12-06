"""Pytest fixtures: isolated in-memory SQLite DB, in-memory Redis ACL store, mocked LLM & HeyKoala."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from dischargeloop import create_app
from dischargeloop.config import Settings
from dischargeloop.models import AppointmentSlot, Caregiver, Patient, User
from dischargeloop.security import hash_password
from dischargeloop.services.redis_store import RedisStore


class FakeHeyKoalaClient:
    """In-memory mock replacement for HeyKoalaClient (never dials real numbers)."""

    def __init__(self, should_succeed: bool = True) -> None:
        self.should_succeed = should_succeed
        self.calls: list[dict[str, Any]] = []
        self.inbound_configs: list[dict[str, Any]] = []
        self.inbound_deletes: list[tuple[str, str]] = []

    def make_phone_call(
        self,
        *,
        to_numbers: list[str],
        webhook_url: str | None = None,
        from_number: str | None = None,
        sip_trunk_id: str | None = None,
        noise_cancellation: bool = True,
        recording_disclosure: bool = False,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "phone_numbers": to_numbers,
                "webhook_url": webhook_url,
                "from_number": from_number,
                "sip_trunk_id": sip_trunk_id,
            }
        )
        if not self.should_succeed:
            return {
                "total": len(to_numbers),
                "successful": 0,
                "failed": len(to_numbers),
                "results": [
                    {
                        "phone_number": n,
                        "success": False,
                        "message": "Simulated carrier failure",
                        "error": "NO_ANSWER",
                    }
                    for n in to_numbers
                ],
            }
        return {
            "total": len(to_numbers),
            "successful": len(to_numbers),
            "failed": 0,
            "results": [
                {
                    "phone_number": n,
                    "success": True,
                    "message": "Dispatched",
                    "room_name": f"room-mock-{len(self.calls)}",
                    "participant_id": "part-1",
                    "sip_call_id": f"sip-{len(self.calls)}",
                    "dispatch_id": f"disp-{len(self.calls)}",
                    "error": None,
                }
                for n in to_numbers
            ],
        }

    def get_recordings(self, room_name: str) -> dict[str, Any]:
        return {"room_name": room_name, "recording_url": f"https://example.test/rec/{room_name}.mp3"}

    def configure_inbound(
        self,
        *,
        phone_number: str,
        webhook_url: str,
        provider: str = "plivo",
        noise_cancellation: bool = True,
        noise_cancellation_provider: str | None = "krisp",
        recording_disclosure: bool = False,
    ) -> dict[str, Any]:
        from dischargeloop.services.heykoala_service import HeyKoalaClient

        formatted = HeyKoalaClient.format_inbound_phone(phone_number, provider)
        entry = {
            "action": "configure",
            "phone_number": formatted,
            "webhook_url": webhook_url,
            "provider": provider,
            "noise_cancellation": noise_cancellation,
            "sip_trunk_id": f"ST_inb_{len(self.inbound_configs) + 1}",
            "dispatch_rule_id": f"DR_inb_{len(self.inbound_configs) + 1}",
            "message": "Configured inbound trunk",
        }
        self.inbound_configs.append(entry)
        return entry

    def update_inbound(
        self,
        *,
        sip_trunk_id: str,
        dispatch_rule_id: str,
        phone_number: str | None = None,
        webhook_url: str | None = None,
        provider: str | None = None,
        noise_cancellation: bool | None = None,
        noise_cancellation_provider: str | None = None,
        recording_disclosure: bool | None = None,
    ) -> dict[str, Any]:
        entry = {
            "action": "update",
            "sip_trunk_id": sip_trunk_id,
            "dispatch_rule_id": f"{dispatch_rule_id}_v2",
            "phone_number": phone_number,
            "webhook_url": webhook_url,
            "provider": provider,
            "message": "Updated inbound rule",
        }
        self.inbound_configs.append(entry)
        return entry

    def delete_inbound(self, *, sip_trunk_id: str, dispatch_rule_id: str) -> dict[str, Any]:
        self.inbound_deletes.append((sip_trunk_id, dispatch_rule_id))
        return {"message": "Deleted inbound config"}


def make_mock_llm_handler(log_calls: list[dict[str, Any]] | None = None):
    """Deterministic structured LLM mock validating prompt redaction and tier routing."""

    def handler(*, mode: str, model: str, tier: str, system_prompt: str, user_prompt: str, schema=None):
        if log_calls is not None:
            log_calls.append({"mode": mode, "model": model, "tier": tier, "user_prompt": user_prompt})
        if mode == "text":
            return "Mocked English clinical text response."

        name = schema.__name__ if schema else ""
        if name == "DischargeExtractionSchema":
            return {
                "diagnosis_summary": "Post-appendectomy recovery",
                "care_plan_title": "Surgical Recovery Plan",
                "medications": [
                    {"name": "Amoxicillin", "dosage": "500mg", "frequency": "TID", "duration_days": 5, "instructions": "After food"}
                ],
                "tasks": [
                    {
                        "task_type": "dressing",
                        "title": "Wound Dressing Change",
                        "description": "Sterile surgical site dressing",
                        "days_after_discharge": 2,
                        "preferred_hour": 10,
                        "reminder_hours_before": 24,
                        "requires_call": True,
                    },
                    {
                        "task_type": "lab_test",
                        "title": "CBC Blood Test",
                        "description": "Check WBC count",
                        "days_after_discharge": 4,
                        "preferred_hour": 9,
                        "reminder_hours_before": 24,
                        "requires_call": True,
                    },
                    {
                        "task_type": "appointment",
                        "title": "Surgeon Follow-up Visit",
                        "description": "Suture review",
                        "days_after_discharge": 7,
                        "preferred_hour": 11,
                        "reminder_hours_before": 24,
                        "requires_call": True,
                    },
                ],
                "general_instructions": ["Keep wound dry", "Return if fever exceeds 101F"],
            }
        if name == "CallOutcomeSchema":
            import re as _re
            from dischargeloop.services.workflows import detect_user_reported_symptoms

            caller_only = []
            for ln in user_prompt.splitlines():
                stripped = _re.sub(r"^\[[^\]]+\]\s*", "", ln.strip())
                head = stripped.split(":", 1)[0].strip().upper() if ":" in stripped else ""
                if head in {"AGENT", "ASSISTANT", "SYSTEM", "CALL PURPOSE", "TRANSCRIPT"}:
                    continue
                caller_only.append(stripped.split(":", 1)[1].strip() if ":" in stripped else stripped)
            lower = " ".join(caller_only).lower()
            sym_reported, sym_sos, sym_notes = detect_user_reported_symptoms("\n".join(user_prompt.splitlines()))
            if "reschedule" in lower or "different time" in lower:
                return {"outcome": "requested_reschedule", "confidence": 0.94, "preferred_time_hint": "next morning", "concern_summary": "Needs later slot"}
            if "help" in lower or "nurse" in lower:
                return {"outcome": "requested_help", "confidence": 0.95, "preferred_time_hint": "", "concern_summary": "Patient reports concern and asks for nurse."}
            if sym_reported:
                return {
                    "outcome": "needs_human_assistance",
                    "confidence": 0.96,
                    "preferred_time_hint": "",
                    "concern_summary": "Patient reported worsening or SOS symptoms.",
                    "reported_worsening_symptoms": True,
                    "sos_alert_triggered": sym_sos,
                    "symptom_notes": sym_notes,
                }
            if "cancel" in lower or "reject" in lower or "won't come" in lower:
                return {"outcome": "rejected", "confidence": 0.92, "preferred_time_hint": "", "concern_summary": "Patient declined visit."}
            if "confirm" in lower or "yes" in lower or "i will be there" in lower:
                return {"outcome": "confirmed", "confidence": 0.97, "preferred_time_hint": "", "concern_summary": "Confirmed attendance."}
            return {"outcome": "unknown", "confidence": 0.6, "preferred_time_hint": "", "concern_summary": "Unclear response"}

        if name == "EscalationSummarySchema":
            is_sos = "sos_symptom_alert" in user_prompt.lower()
            return {
                "ai_summary": "Patient requires prompt nurse review due to missed follow-up or SOS symptom report.",
                "pending_action": "Call patient/caregiver urgently to confirm recovery status and assess symptoms.",
                "priority": "critical" if is_sos else "high",
            }
        raise ValueError(f"Unexpected schema {name}")

    return handler


@pytest.fixture
def test_context(tmp_path):
    """Build isolated Flask app with in-memory DB, RedisStore, mocked LLM & HeyKoala."""
    llm_calls: list[dict[str, Any]] = []
    settings = Settings(
        flask_env="testing",
        secret_key="test-secret-key",
        app_base_url="http://localhost:5000",
        is_serverless=False,
        upload_dir=str(tmp_path / "uploads"),
        database_url="sqlite:///:memory:",
        mysql_host="localhost",
        mysql_port=3306,
        mysql_database="test",
        mysql_user="test",
        redis_uri="",
        redis_allowed_prefixes=("cache:", "app:"),
        openai_base_url="https://openrouter.ai/api/v1",
        openai_api_key="test-key",
        llm_model_haiku="anthropic/claude-haiku-5.5",
        llm_model_sonnet="anthropic/claude-sonnet-5.5",
        llm_model_opus="anthropic/claude-opus-5.5",
        heykoala_base_url="https://worker.heykoala.ai",
        heykoala_api_key="test-hk-key",
        heykoala_from_number="+918031087499",
        heykoala_sip_trunk_id="ST_hcrgU6zDM4Au",
        heykoala_webhook_url="http://localhost:5000/webhooks/heykoala/config",
        enable_scheduler=False,
        max_call_retries=2,
        retry_interval_minutes=15,
    )
    redis_store = RedisStore(redis_uri="", allowed_prefixes=("cache:", "app:"))
    fake_koala = FakeHeyKoalaClient()
    app = create_app(
        settings_override=settings,
        redis_store_override=redis_store,
        llm_mock_handler=make_mock_llm_handler(llm_calls),
        heykoala_client_override=fake_koala,
    )
    db = app.extensions["db"]
    db.create_all()

    with db.session_scope() as s:
        admin = User(email="admin@test.local", full_name="Admin User", role="admin", password_hash=hash_password("pass123"))
        doctor = User(email="doc@test.local", full_name="Dr. Smith", role="doctor", password_hash=hash_password("pass123"))
        nurse = User(email="nurse@test.local", full_name="Nurse Jane", role="nurse", password_hash=hash_password("pass123"))
        s.add_all([admin, doctor, nurse])
        s.flush()

        patient = Patient(
            mrn="MRN-1001",
            full_name="Rohan Mehta",
            phone="+919876543210",
            email="rohan.mehta@example.com",
            address="42 MG Road, Bengaluru",
            primary_diagnosis="Appendectomy",
            assigned_doctor_id=doctor.id,
            assigned_nurse_id=nurse.id,
        )
        s.add(patient)
        s.flush()

        s.add(
            Caregiver(
                patient_id=patient.id,
                full_name="Priya Mehta",
                relationship_label="Spouse",
                phone="+919811112222",
                is_primary=True,
                preferred_for_calls=False,
            )
        )

        base = (datetime.now() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        for idx, stype in enumerate(["doctor", "lab_test", "dressing", "home_sample_collection"]):
            s.add(
                AppointmentSlot(
                    slot_type=stype,
                    provider_id=doctor.id if stype == "doctor" else None,
                    provider_name="Dr. Smith" if stype == "doctor" else f"{stype} Team",
                    location="Clinic A" if stype != "home_sample_collection" else "Patient Home",
                    slot_start=base + timedelta(hours=idx * 2),
                    slot_end=base + timedelta(hours=idx * 2, minutes=30),
                    capacity=2,
                    booked_count=0,
                    is_available=True,
                )
            )

    return {
        "app": app,
        "client": app.test_client(),
        "db": db,
        "redis": redis_store,
        "koala": fake_koala,
        "llm_calls": llm_calls,
    }
