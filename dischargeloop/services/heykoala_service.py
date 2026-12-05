"""HeyKoala Voice API integration (English outbound calls, IST prompts, transcripts & recordings)."""

from __future__ import annotations

import re
from datetime import datetime, time as dt_time
from typing import Any
from urllib.parse import quote

import requests

from dischargeloop.config import Settings
from dischargeloop.models import Appointment, AppointmentSlot, CarePlanTask, Patient, VoiceCall
from dischargeloop.timezone import IST, UTC, format_ist, now_ist, today_ist

_TRANSCRIPT_LINE_RE = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s*(AGENT|USER|ASSISTANT|CALLER)\s*:\s*(.*)$", re.I)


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
) -> str:
    """Generate a concise English-only reminder script using Indian Standard Time (IST)."""
    greeting_target = (
        f"caregiver for {patient.full_name}" if recipient_type == "caregiver" else patient.full_name
    )
    if appointment is not None:
        when_str = format_ist(appointment.scheduled_start, "%A, %d %B at %I:%M %p IST")
        kind = appointment.appointment_type.replace("_", " ")
        return (
            f"Hello, this is DischargeLoop Care Assistant calling for {greeting_target}. "
            f"This is an automated English reminder for your upcoming {kind} appointment "
            f"scheduled on {when_str} at {appointment.location or 'the hospital clinic'} "
            f"(confirmation code {appointment.confirmation_code}). "
            f"Please let me know if you confirm this slot, want to reschedule, or need a nurse to call you."
        )

    if task is not None:
        when_str = format_ist(task.due_at, "%A, %d %B at %I:%M %p IST")
        return (
            f"Hello, this is DischargeLoop Care Assistant calling for {greeting_target}. "
            f"This is an English follow-up reminder for your {task.task_type.replace('_', ' ')}: "
            f"{task.title}, scheduled for {when_str}. "
            f"Please confirm if you are on track for this task, or let me know if you need to reschedule or speak with a nurse."
        )

    return (
        f"Hello, this is DischargeLoop Care Assistant calling for {greeting_target}. "
        f"I am checking in regarding your {call_purpose.replace('_', ' ')}. "
        f"Please let me know how you are feeling and whether you need an appointment update or nurse assistance."
    )


def build_runtime_agent_config(
    *,
    settings: Settings,
    voice_call: VoiceCall,
    patient: Patient,
    task: CarePlanTask | None,
    appointment: Appointment | None,
    available_slots: list[AppointmentSlot],
) -> dict[str, Any]:
    """Build the runtime agent config JSON matching HeyKoala worker contract in IST."""
    slot_summary = "\n".join(
        f"- Slot #{s.id}: {s.slot_type.replace('_', ' ')} with {s.provider_name} on "
        f"{format_ist(s.slot_start, '%a %d %b %Y, %I:%M %p IST')} at {s.location}"
        for s in available_slots[:8]
    ) or "No immediate slots listed."

    appt_details = (
        f"ID #{appointment.id} ({appointment.appointment_type}), "
        f"{format_ist(appointment.scheduled_start, '%d %b %Y, %I:%M %p IST')}, "
        f"location={appointment.location}, status={appointment.status}, code={appointment.confirmation_code}"
        if appointment
        else "None"
    )
    task_details = (
        f"{task.title} ({task.task_type}) due {format_ist(task.due_at, '%d %b %Y, %I:%M %p IST')} [{task.status}]"
        if task
        else "General follow-up"
    )

    system_prompt = (
        "You are DischargeLoop's English-only hospital post-discharge care assistant in India.\n"
        f"Current Time (IST): {format_ist(now_ist(), '%A, %d %b %Y, %I:%M %p IST')}\n"
        f"Call ID: {voice_call.id} | Patient: {patient.full_name} (MRN {patient.mrn}) | Recipient: {voice_call.recipient_type}\n"
        f"Diagnosis: {patient.primary_diagnosis or 'Post-discharge care'}\n"
        f"Purpose: {voice_call.call_purpose.replace('_', ' ')}\n"
        f"Current Appointment in Database: {appt_details}\n"
        f"Care-Plan Task in Database: {task_details}\n"
        f"Verified Available Slots in Database:\n{slot_summary}\n"
        "Strict Rules:\n"
        "1. Speak in polite, clear English ONLY, using Indian Standard Time (IST) for all dates and times.\n"
        "2. Accuracy & Database Rules: ONLY state appointments, slot options, locations, and confirmation codes present above. Never invent dates, slots, or medical instructions.\n"
        "3. Ask to Wait When Checking: Before confirming or checking reschedule options, politely say 'Please hold on for a moment while I verify this in our hospital schedule.'\n"
        "4. Confirmation: When the caller confirms, declines, picks one of the verified slots above, or asks for nurse help, repeat the exact confirmed date/time in IST and clearly state what our system will update right after this call.\n"
        "5. Escalation: If the caller reports pain, fever, medication confusion, or asks for a human, reassure them warmly that a nurse will call back shortly."
    )

    base = settings.app_base_url.rstrip("/")
    first_message = (
        voice_call.ai_script
        or f"Hello, this is the DischargeLoop care team calling for {patient.full_name}. May I confirm your upcoming follow-up?"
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
            "config": {"model": "gpt-5.4-mini", "temperature": 0.3},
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
            "appointment_id": appointment.id if appointment else None,
            "care_plan_task_id": task.id if task else None,
        },
    }
