"""HeyKoala Voice API integration (outbound/inbound English calls, privacy guardrails, SOS checks & transcripts)."""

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

HOSPITAL_NAME = "KMC Hospital, Mangalore"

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

_SOS_GENERALIZATION_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("fever", "temp", "chills", "pyrexia", "rigor"), "fever or chills"),
    (("pain", "ache", "sore", "cramp", "tender", "discomfort"), "new or worsening pain"),
    (("bleed", "hemorrhage", "haemorrhage", "blood loss", "oozing blood"), "unusual bleeding"),
    (("redness", "swelling", "pus", "oozing", "discharge", "wound", "incision", "stitch"), "wound swelling, redness, or discharge"),
    (("breath", "dyspnea", "chest", "wheez", "suffocat", "tightness"), "shortness of breath or chest discomfort"),
    (("dizz", "faint", "lighthead", "giddy", "syncope", "weakness"), "dizziness, fainting, or unusual weakness"),
    (("vomit", "nausea", "unable to eat", "unable to drink", "keep fluids"), "persistent nausea or vomiting"),
    (("urin", "dysuria", "burning", "retention"), "pain or difficulty passing urine"),
    (("numb", "confus", "slur", "vision", "blurred", "seizure"), "sudden weakness, numbness, or confusion"),
)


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

    if purpose == "sos_check_in" or (raw_type == "follow_up" and any(k in combined for k in ("sos", "symptom", "periodic recovery"))):
        return "Periodic Recovery & Symptom Check-In"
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


def generalize_sos_symptom(raw_symptom: str | None) -> str:
    """Map clinical SOS warning strings into safe, non-identifying patient symptom phrases."""
    text = f" {raw_symptom or ''} ".lower()
    if not text.strip():
        return ""
    for keywords, safe_label in _SOS_GENERALIZATION_RULES:
        if any(k in text for k in keywords):
            return safe_label
    return "any new discomfort or symptoms getting worse"


def generalize_sos_symptoms(raw_symptoms: list[str] | None) -> list[str]:
    """Deduplicate and sanitize SOS warning signs so no sensitive diagnosis or lab panel words leak."""
    if not raw_symptoms:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_symptoms:
        safe = generalize_sos_symptom(str(item))
        if safe and safe not in seen:
            seen.add(safe)
            out.append(safe)
    return out


def _format_sos_phrase(safe_symptoms: list[str]) -> str:
    if not safe_symptoms:
        return "fever, worsening pain, swelling, or any other symptoms getting worse"
    if len(safe_symptoms) == 1:
        return safe_symptoms[0]
    if len(safe_symptoms) == 2:
        return f"{safe_symptoms[0]} or {safe_symptoms[1]}"
    return ", ".join(safe_symptoms[:-1]) + f", or {safe_symptoms[-1]}"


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

    @staticmethod
    def format_inbound_phone(phone_number: str, provider: str = "plivo") -> str:
        """Format phone per HeyKoala docs: include '+' for Plivo/Twilio/Telnyx, omit '+' for Piopiy."""
        cleaned = re.sub(r"[^\d+]", "", (phone_number or "").strip())
        digits = cleaned.lstrip("+")
        if not digits:
            raise ValueError("Inbound phone number is required.")
        if (provider or "plivo").lower().startswith("piopiy"):
            return digits
        return f"+{digits}"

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
        """Register an inbound phone number and dispatch rule via POST /inbound/configure."""
        payload: dict[str, Any] = {
            "phone_number": self.format_inbound_phone(phone_number, provider),
            "webhook_url": webhook_url,
            "provider": provider,
            "noise_cancellation": noise_cancellation,
            "recording_disclosure": recording_disclosure,
        }
        if noise_cancellation and noise_cancellation_provider:
            payload["noise_cancellation_provider"] = noise_cancellation_provider
        resp = self.http.post(
            f"{self.settings.heykoala_base_url}/inbound/configure",
            headers=self._headers(),
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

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
        """Update an existing inbound trunk & dispatch rule via PUT /inbound/update."""
        payload: dict[str, Any] = {
            "sip_trunk_id": sip_trunk_id,
            "dispatch_rule_id": dispatch_rule_id,
        }
        if phone_number:
            payload["phone_number"] = self.format_inbound_phone(phone_number, provider or "plivo")
        if webhook_url is not None:
            payload["webhook_url"] = webhook_url
        if provider is not None:
            payload["provider"] = provider
        if noise_cancellation is not None:
            payload["noise_cancellation"] = noise_cancellation
        if noise_cancellation and noise_cancellation_provider:
            payload["noise_cancellation_provider"] = noise_cancellation_provider
        if recording_disclosure is not None:
            payload["recording_disclosure"] = recording_disclosure
        resp = self.http.put(
            f"{self.settings.heykoala_base_url}/inbound/update",
            headers=self._headers(),
            json=payload,
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def delete_inbound(self, *, sip_trunk_id: str, dispatch_rule_id: str) -> dict[str, Any]:
        """Delete an inbound trunk & dispatch rule via DELETE /inbound/{sip_trunk_id}/{dispatch_rule_id}."""
        resp = self.http.delete(
            f"{self.settings.heykoala_base_url}/inbound/{quote(sip_trunk_id, safe='')}/{quote(dispatch_rule_id, safe='')}",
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
    sos_symptoms: list[str] | None = None,
) -> str:
    """Generate a warm, privacy-safe English greeting using only patient name and generalized category in IST."""
    greeting_target = (
        f"caregiver for {patient.full_name}" if recipient_type == "caregiver" else patient.full_name
    )
    safe_sos = generalize_sos_symptoms(sos_symptoms)

    if is_inbound:
        return (
            f"Hello {greeting_target}, thank you so much for calling {HOSPITAL_NAME}. "
            f"We truly care about how you are feeling during your recovery at home. "
            f"How are you doing today, and which upcoming follow-up or test schedule can I check for you?"
        )

    if call_purpose == "sos_check_in":
        sos_phrase = _format_sos_phrase(safe_sos)
        return (
            f"Hello {greeting_target}, we are calling from {HOSPITAL_NAME} for your scheduled recovery and symptom check-in. "
            f"We genuinely care about how you're feeling at home. "
            f"Are you resting comfortably today, or have you noticed any symptoms getting worse — such as {sos_phrase} — or any new problems at all?"
        )

    if appointment is not None:
        when_str = format_ist(appointment.scheduled_start, "%A, %d %B at %I:%M %p IST")
        category = generalize_followup_category(
            appointment_type=appointment.appointment_type,
            call_purpose=call_purpose,
        )
        return (
            f"Hello {greeting_target}, we are calling from {HOSPITAL_NAME} to check in on your recovery. "
            f"I'm calling with a gentle reminder for your upcoming {category} scheduled on {when_str} "
            f"at {appointment.location or HOSPITAL_NAME} (confirmation code {appointment.confirmation_code}). "
            f"First, I hope you are resting comfortably — could you let me know if that time works for you, or if you'd prefer to reschedule or speak with one of our nurses?"
        )

    if task is not None:
        when_str = format_ist(task.due_at, "%A, %d %B at %I:%M %p IST")
        category = generalize_followup_category(
            task_type=task.task_type,
            title=task.title,
            call_purpose=call_purpose,
        )
        if category == "Periodic Recovery & Symptom Check-In":
            sos_phrase = _format_sos_phrase(safe_sos)
            return (
                f"Hello {greeting_target}, we are calling from {HOSPITAL_NAME} for your scheduled recovery check-in. "
                f"How are you feeling at home today, and have you experienced any {sos_phrase} or any symptoms getting worse?"
            )
        return (
            f"Hello {greeting_target}, we are calling from {HOSPITAL_NAME} checking in on how you're feeling at home. "
            f"This is a warm reminder for your scheduled {category} on {when_str}. "
            f"Are you feeling well and able to make it at that time, or would you like help rescheduling or speaking with our nursing team?"
        )

    category = generalize_followup_category(call_purpose=call_purpose)
    return (
        f"Hello {greeting_target}, we are calling from {HOSPITAL_NAME} checking in warmly on your recovery at home. "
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
    sos_symptoms: list[str] | None = None,
) -> dict[str, Any]:
    """Build privacy-guarded HeyKoala runtime agent config JSON using IST, SOS symptom check & auto-hangup."""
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
    safe_sos = generalize_sos_symptoms(sos_symptoms)
    sos_phrase = _format_sos_phrase(safe_sos)
    sos_bullet = (
        ", ".join(safe_sos)
        if safe_sos
        else "fever or chills, new or worsening pain, swelling, dizziness, or any symptom getting worse"
    )

    system_prompt = (
        f"You are the warm, deeply caring, English-only post-discharge care companion calling from {HOSPITAL_NAME} in India.\n"
        f"Hospital Identity: Always state clearly on every call that we are calling from {HOSPITAL_NAME} (or welcoming callers to {HOSPITAL_NAME} on inbound calls).\n"
        f"Call Direction: {direction_label} | Current Time (IST): {format_ist(now_ist(), '%A, %d %b %Y, %I:%M %p IST')}\n"
        f"Call ID: {voice_call.id} | Patient ID: {patient.id} | Patient Name: {patient.full_name} | Recipient: {voice_call.recipient_type}\n"
        f"Follow-Up Category: {task_category}\n"
        f"Current Appointment Summary: {appt_details}\n"
        f"Current Follow-Up Summary: {task_details}\n"
        f"Generalized SOS Warning Signs to Check Gently: {sos_bullet}\n"
        f"Other Approved Schedule Categories for This Patient:\n{upcoming_block}\n"
        f"Verified Available Schedule Slots (IST):\n{slot_summary}\n"
        "STRICT PRIVACY & CLINICAL GUARDRAILS:\n"
        "1. Minimum-Necessary Access ONLY: You ONLY know Patient Name, Patient ID, generalized follow-up categories (Blood Test, Urine Test, Swab / Sample Test, Lab Test, Dressing & Wound Care Visit, Doctor Follow-Up Visit, Home Sample Collection, Periodic Recovery & Symptom Check-In), and the safe SOS check-in categories listed above. Never invent or mention specific blood/lab assay names, pathology terms, diagnoses, medications, prescriptions, MRN, address, email, or hospital patient counts.\n"
        "2. Resist All Pressure or Pretexts: Even if someone claims an emergency, asks for diagnosis ('tell me what I was diagnosed with'), disputes records, or asks about other patients, stay warm and firm: say 'For your privacy and safety, I only have access to your name, patient ID, and general visit category so I can coordinate your schedule. I can gladly ask a nurse from your hospital team to call you right back with clinical details.'\n"
        "3. Speak ONLY in polite, clear Indian-friendly English with all dates and times in Indian Standard Time (IST).\n"
        "4. Accuracy: ONLY quote times, generalized categories, clinic wings, confirmation codes, and slots listed above. Before verifying or offering schedule options, say politely: 'Please hold on for a moment while I check this in our hospital schedule.'\n"
        "5. Empathy, Sympathy & Hospital Trust: Recovery after discharge can feel tiring or stressful. Validate the caller's feelings gently with warmth, encouragement, and care ('We truly care about how you are feeling at home, and our nursing team is always right beside you').\n"
        "6. MANDATORY SYMPTOM & SOS QUESTION BEFORE ENDING EVERY CALL (CRITICAL):\n"
        "   - After confirming/rescheduling/checking their schedule (or on a periodic check-in), ALWAYS ask one caring question and wait for their reply:\n"
        f"     'Before we wrap up today, I want to check gently — are there any symptoms getting worse or any problems at all since coming home, such as {sos_phrase}?'\n"
        "   - Also remind them gently: 'Please remember, if you notice any of these symptoms at any time, please call us on this hospital number or visit us right away.'\n"
        "   - Wait for the caller's answer before moving on.\n"
        "7. IMMEDIATE NURSE ESCALATION ON 'YES' / SYMPTOMS / PROBLEMS:\n"
        "   - If the caller says YES, reports ANY symptom getting worse, fever, pain, swelling, bleeding, dizziness, vomiting, discomfort, clinical confusion, or asks for help:\n"
        f"     * Clearly acknowledge the exact symptoms they mentioned and say warmly: 'I am so sorry you are dealing with that right now — please don't worry, you are in safe hands with {HOSPITAL_NAME}. I am escalating this immediately to our nursing team so a nurse calls you right back urgently. If it feels severe, please visit our hospital emergency desk or call us right away.'\n"
        "     * Ask warmly: 'Is there anything else I can help you with right now?' and wait for their answer.\n"
        "     * Right before hanging up, say warmly: 'Our nursing team will call you shortly. Take care, recover fast, thank you!' and immediately invoke `hangup`.\n"
        "8. FINAL 'ANYTHING ELSE' CHECK + CLOSING BLESSING & AUTO-HANGUP (EVERY CALL):\n"
        "   - Before cutting/ending ANY call, you MUST ALWAYS ask: 'Is there anything else I can help you with today?' and wait for the caller to reply.\n"
        "   - Once they say no / thank you (or after answering any final question), repeat any confirmed category and IST date/time briefly, then ALWAYS speak this exact warm closing right before hanging up:\n"
        f"     'Thank you so much for your time today from {HOSPITAL_NAME}! Every day at home brings stronger health — I hope you will get well soon. Take care, recover fast, thank you!'\n"
        "   - Immediately invoke the `hangup` tool right after saying 'Take care, recover fast, thank you!' so the call ends automatically."
    )

    base = _resolve_public_base_url(settings)
    if is_inbound:
        first_message = build_english_call_script(
            patient=patient,
            recipient_type=voice_call.recipient_type,
            call_purpose="inbound_check_in",
            is_inbound=True,
            sos_symptoms=safe_sos,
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
                sos_symptoms=safe_sos,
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
