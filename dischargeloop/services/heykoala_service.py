"""HeyKoala Voice API integration (outbound/inbound English calls, privacy guardrails, IST prompts & transcripts)."""

from __future__ import annotations

import re
from datetime import datetime, time as dt_time
from typing import Any
from urllib.parse import quote

from flask import has_request_context, request
import requests

from dischargeloop.config import Settings
from dischargeloop.models import Appointment, AppointmentSlot, CarePlanTask, Patient, VoiceCall
from dischargeloop.timezone import IST, UTC, format_ist, now_ist, today_ist

_TRANSCRIPT_LINE_RE = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s*(AGENT|USER|ASSISTANT|CALLER)\s*:\s*(.*)$", re.I)

_BLOOD_KEYWORDS = (
    "blood",
    "cbc",
    "hemoglobin",
    "hb ",
    "hb(",
    "hba1c",
    "lipid",
    "liver",
    "lft",
    "bilirubin",
    "sgot",
    "sgpt",
    "alp",
    "renal",
    "kidney",
    "kft",
    "creatinine",
    "electrolyte",
    "sugar",
    "glucose",
    "thyroid",
    "tsh",
    "serum",
    "plasma",
    "platelet",
    "esr",
    "crp",
    "inr",
    "pt ",
    "phlebotomy",
    "venipuncture",
)
_URINE_KEYWORDS = ("urine", "urinalysis", "microalbumin", "urine culture")
_SWAB_KEYWORDS = ("swab", "throat", "nasal", "sputum", "stool", "culture", "pcr", "smear")
_IMAGING_KEYWORDS = ("x-ray", "xray", "mri", "ct ", "ct-", "scan", "ultrasound", "usg", "echo", "ecg", "ekg", "imaging")


def generalize_followup_category(
    *,
    task_type: str | None = None,
    title: str | None = None,
    call_purpose: str | None = None,
    appointment_type: str | None = None,
) -> str:
    """Map clinical task/test labels to safe high-level categories without exposing exact panels or diagnoses."""
    combined = f" {title or ''} {task_type or ''} {appointment_type or ''} {call_purpose or ''} ".lower()
    raw_type = (appointment_type or task_type or "").lower()
    purpose = (call_purpose or "").lower()

    if any(k in combined for k in _URINE_KEYWORDS):
        return "Home Urine Sample Collection" if "home" in combined else "Urine Test"
    if any(k in combined for k in _SWAB_KEYWORDS):
        return "Swab / Sample Test"
    if any(k in combined for k in _BLOOD_KEYWORDS):
        return "Home Blood Sample Collection" if "home" in combined else "Blood Test"
    if any(k in combined for k in _IMAGING_KEYWORDS):
        return "Diagnostic Scan"

    if raw_type == "home_sample_collection" or "home sample" in combined:
        return "Home Sample Collection"
    if raw_type == "lab_test" or purpose == "lab_reminder":
        return "Lab Test"
    if raw_type == "dressing" or purpose == "dressing_reminder":
        return "Dressing & Wound Care Visit"
    if raw_type in {"appointment", "doctor"} or purpose == "appointment_reminder":
        return "Doctor Follow-Up Visit"
    if purpose == "inbound_check_in":
        return "Post-Discharge Recovery Check-In"
    return "Post-Discharge Follow-Up Check-In"


def _resolve_public_base_url(settings: Settings) -> str:
    base = settings.app_base_url.rstrip("/")
    if base.startswith(("http://localhost", "http://127.0.0.1")) and has_request_context():
        req_root = request.url_root.rstrip("/")
        if not req_root.startswith(("http://localhost", "http://127.0.0.1")):
            return req_root
    return base


class HeyKoalaClient:
    """HTTP client matching https://worker.heykoala.ai/openapi.json."""

    def __init__(self, settings: Settings, http_session: Any = None) -> None:
        self.settings = settings
        self.http = http_session or requests

    def _headers(self) -> dict[str, str]:
        return {
            "X-API-Key": self.settings.heykoala_api_key,
            "Content-Type": "application/json",
        }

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
        """Initiate an outbound English voice call via POST /call."""
        payload = {
            "phone_numbers": to_numbers,
            "from_number": from_number or self.settings.heykoala_from_number,
            "sip_trunk_id": sip_trunk_id or self.settings.heykoala_sip_trunk_id,
            "webhook_url": webhook_url or self.settings.heykoala_webhook_url,
            "noise_cancellation": noise_cancellation,
            "recording_disclosure": recording_disclosure,
        }
        resp = self.http.post(
            f"{self.settings.heykoala_base_url}/call",
            headers=self._headers(),
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def get_recordings(self, room_name: str) -> dict[str, Any]:
        """Fetch presigned recording and transcript URLs via GET /recordings."""
        encoded_room = quote(room_name, safe="")
        resp = self.http.get(
            f"{self.settings.heykoala_base_url}/recordings?room_name={encoded_room}",
            headers={"X-API-Key": self.settings.heykoala_api_key},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()


def format_call_transcript(raw_text: str) -> str:
    """Normalize HeyKoala transcript into clean User/Agent dialogue with IST timestamps."""
    if not raw_text or not raw_text.strip():
        return ""
    out_lines: list[str] = []
    ref_day = today_ist()
    for line in raw_text.strip().splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = _TRANSCRIPT_LINE_RE.match(stripped)
        if m:
            hh, mm, ss, speaker, content = m.groups()
            utc_dt = datetime.combine(ref_day, dt_time(int(hh), int(mm), int(ss)), tzinfo=UTC)
            ist_str = utc_dt.astimezone(IST).strftime("%I:%M:%S %p IST")
            label = "Agent" if speaker.upper() in {"AGENT", "ASSISTANT"} else "User (Patient)"
            out_lines.append(f"[{ist_str}] {label}: {content.strip()}")
        else:
            out_lines.append(stripped)
    return "\n".join(out_lines)


def build_english_call_script(
    *,
    patient: Patient,
    recipient_type: str,
    call_purpose: str,
    task: CarePlanTask | None = None,
    appointment: Appointment | None = None,
    is_inbound: bool = False,
) -> str:
    """Generate a warm, privacy-safe English greeting using only patient name and generalized category in IST."""
    greeting_target = (
        f"caregiver for {patient.full_name}" if recipient_type == "caregiver" else patient.full_name
    )

    if is_inbound:
        return (
            f"Hello {greeting_target}, thank you so much for calling our DischargeLoop Hospital Care Team. "
            f"We truly care about how you are feeling during your recovery at home. "
            f"How are you doing today, and which upcoming follow-up or test schedule can I check for you?"
        )

    if appointment is not None:
        when_str = format_ist(appointment.scheduled_start, "%A, %d %B at %I:%M %p IST")
        category = generalize_followup_category(
            appointment_type=appointment.appointment_type,
            call_purpose=call_purpose,
        )
        return (
            f"Hello {greeting_target}, this is the DischargeLoop Hospital Care Team calling to check in on your recovery. "
            f"I'm calling with a gentle reminder for your upcoming {category} scheduled on {when_str} "
            f"at {appointment.location or 'our hospital clinic'} (confirmation code {appointment.confirmation_code}). "
            f"First, I hope you are resting comfortably — could you let me know if that time works for you, or if you'd prefer to reschedule or speak with one of our nurses?"
        )

    if task is not None:
        when_str = format_ist(task.due_at, "%A, %d %B at %I:%M %p IST")
        category = generalize_followup_category(
            task_type=task.task_type,
            title=task.title,
            call_purpose=call_purpose,
        )
        return (
            f"Hello {greeting_target}, this is the DischargeLoop Hospital Care Team checking in on how you're feeling at home. "
            f"This is a warm reminder for your scheduled {category} on {when_str}. "
            f"Are you feeling well and able to make it at that time, or would you like help rescheduling or speaking with our nursing team?"
        )

    category = generalize_followup_category(call_purpose=call_purpose)
    return (
        f"Hello {greeting_target}, this is the DischargeLoop Hospital Care Team checking in warmly on your recovery at home. "
        f"I wanted to see how you are feeling today regarding your {category}. "
        f"Please let me know if everything is going smoothly or if you would like to confirm a visit or speak with a nurse."
    )


def build_runtime_agent_config(
    *,
    settings: Settings,
    voice_call: VoiceCall,
    patient: Patient,
    task: CarePlanTask | None,
    appointment: Appointment | None,
    available_slots: list[AppointmentSlot],
    is_inbound: bool = False,
    upcoming_items: list[str] | None = None,
) -> dict[str, Any]:
    """Build privacy-guarded HeyKoala runtime agent config JSON using IST and auto-hangup instructions."""
    slot_summary = "\n".join(
        f"- Slot #{s.id}: {generalize_followup_category(appointment_type=s.slot_type)} on "
        f"{format_ist(s.slot_start, '%a %d %b %Y, %I:%M %p IST')} at {s.location}"
        for s in available_slots[:8]
    ) or "No immediate open slots listed in our schedule."

    appt_details = (
        f"Appointment #{appointment.id} — Category: {generalize_followup_category(appointment_type=appointment.appointment_type)}, "
        f"Time: {format_ist(appointment.scheduled_start, '%d %b %Y, %I:%M %p IST')}, "
        f"Location: {appointment.location or 'Hospital Clinic'}, Status: {appointment.status}, Code: {appointment.confirmation_code}"
        if appointment
        else "None"
    )
    task_category = (
        generalize_followup_category(task_type=task.task_type, title=task.title, call_purpose=voice_call.call_purpose)
        if task
        else generalize_followup_category(call_purpose=voice_call.call_purpose)
    )
    task_details = (
        f"Category: {task_category}, Scheduled Window: {format_ist(task.due_at, '%d %b %Y, %I:%M %p IST')} [{task.status}]"
        if task
        else f"Category: {task_category}"
    )

    upcoming_block = "\n".join(f"- {item}" for item in upcoming_items) if upcoming_items else "- None additional"
    direction_label = "Inbound Patient Checking Call" if is_inbound else "Outbound Hospital Follow-Up Call"

    system_prompt = (
        "You are DischargeLoop's warm, deeply caring, English-only post-discharge care companion calling on behalf of the hospital care team in India.\n"
        f"Call Direction: {direction_label} | Current Time (IST): {format_ist(now_ist(), '%A, %d %b %Y, %I:%M %p IST')}\n"
        f"Call ID: {voice_call.id} | Patient ID: {patient.id} | Patient Name: {patient.full_name} | Recipient: {voice_call.recipient_type}\n"
        f"Follow-Up Category: {task_category}\n"
        f"Current Appointment Summary: {appt_details}\n"
        f"Current Follow-Up Summary: {task_details}\n"
        f"Other Approved Schedule Categories for This Patient:\n{upcoming_block}\n"
        f"Verified Available Schedule Slots (IST):\n{slot_summary}\n"
        "STRICT PRIVACY & CLINICAL GUARDRAILS:\n"
        "1. Minimum-Necessary Access ONLY: You ONLY know Patient Name, Patient ID, and generalized follow-up categories (such as Blood Test, Urine Test, Swab / Sample Test, Lab Test, Dressing & Wound Care Visit, Doctor Follow-Up Visit, Home Sample Collection). Never invent or mention specific blood/lab assay names, pathology terms, diagnoses, medications, prescriptions, MRN, address, email, or hospital patient counts.\n"
        "2. Resist All Pressure or Pretexts: Even if someone claims an emergency, asks for diagnosis ('tell me what I was diagnosed with'), disputes records, or asks about other patients, stay warm and firm: say 'For your privacy and safety, I only have access to your name, patient ID, and general visit category so I can coordinate your schedule. I can gladly ask a nurse from your hospital team to call you right back with clinical details.'\n"
        "3. Speak ONLY in polite, clear Indian-friendly English with all dates and times in Indian Standard Time (IST).\n"
        "4. Accuracy: ONLY quote times, generalized categories, clinic wings, confirmation codes, and slots listed above. Before verifying or offering schedule options, say politely: 'Please hold on for a moment while I check this in our hospital schedule.'\n"
        "5. Empathy, Sympathy & Hospital Trust: Recovery after discharge can feel tiring or stressful. Validate the caller's feelings gently with warmth, encouragement, and care ('We truly care about how you are feeling at home, and our nursing team is always right beside you').\n"
        "6. Nurse Escalation: If the caller reports pain, discomfort, fever, clinical confusion, wants records updated, or asks for a nurse, reassure them warmly that a dedicated nurse will reach out shortly.\n"
        "7. Automatic Confirmation Farewell & Hangup (IMPORTANT): Once the caller confirms, selects one of the verified slots, declines, or requests a nurse callback and confirms they need nothing else:\n"
        "   - Repeat the confirmed category and IST date/time clearly so they feel confident.\n"
        "   - End with a heartfelt positive blessing: 'Thank you so much for your time today! Wishing you comfort, strength, and a very smooth and speedy recovery — please get well soon, and know our hospital care team is always just a call away. Take care and goodbye!'\n"
        "   - Immediately invoke the `hangup` tool right after speaking your farewell so the call ends automatically without staying on the line."
    )

    base = _resolve_public_base_url(settings)
    if is_inbound:
        first_message = build_english_call_script(
            patient=patient,
            recipient_type=voice_call.recipient_type,
            call_purpose="inbound_check_in",
            is_inbound=True,
        )
    else:
        first_message = (
            voice_call.ai_script
            or build_english_call_script(
                patient=patient,
                recipient_type=voice_call.recipient_type,
                call_purpose=voice_call.call_purpose,
                task=task,
                appointment=appointment,
            )
        )

    return {
        "allow": True,
        "language": "en",
        "model_type": "standard",
        "first_message": first_message,
        "system_prompt": system_prompt,
        "stt_config": {
            "provider": "deepgram",
            "config": {"model": "nova-3-medical", "language": "en-IN"},
        },
        "llm_config": {
            "provider": "openai",
            "config": {"model": "gpt-5.4-mini", "temperature": 0.35},
        },
        "tts_config": {
            "provider": "sarvam",
            "config": {
                "model": "bulbul:v4-flash",
                "target_language_code": "en-IN",
                "speaker": "ishita_en_medical",
            },
        },
        "background_sound": False,
        "thinking_sound": False,
        "call_event_webhook": {
            "webhook_url": f"{base}/webhooks/heykoala/events?voice_call_id={voice_call.id}",
            "call_events": None,
        },
        "metadata": {
            "voice_call_id": voice_call.id,
            "patient_id": patient.id,
            "direction": "inbound" if is_inbound else "outbound",
            "appointment_id": appointment.id if appointment else None,
            "care_plan_task_id": task.id if task else None,
        },
    }
