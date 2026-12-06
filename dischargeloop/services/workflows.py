"""LangGraph workflows for discharge extraction, SOS symptom detection, call outcomes, and escalations."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from dischargeloop.services.llm_router import LLMRouter
    from dischargeloop.services.pii_redactor import PIIRedactor
from dischargeloop.timezone import IST, UTC, today_ist

_WARNING_CUE_RE = re.compile(
    r"\b(sos|red\s*flag|warning|in\s+case\s+of|call\s+(?:us|hospital|clinic|doctor|nurse)|"
    r"visit\s+(?:us|hospital|emergency|er|immediately|urgently)|seek\s+(?:care|medical|help)|"
    r"return\s+if|report\s+if|contact\s+us\s+if|emergency)\b",
    re.I,
)

_SOS_KEYWORD_CATALOG: tuple[tuple[str, str], ...] = (
    (r"\b(fever|high\s+temp(?:erature)?|10[0-9](?:\.\d+)?\s*[fc]?|chills)\b", "High fever or chills"),
    (r"\b(worsening\s+pain|severe\s+pain|pain|discomfort|ache|cramp(?:s|ing)?)\b", "Worsening or severe pain"),
    (r"\b(bleed(?:ing)?|hemorrhage|blood\s+loss|oozing)\b", "Unusual bleeding or oozing"),
    (r"\b(swelling|redness|pus|wound\s+discharge|foul\s+smell|infection)\b", "Wound redness, swelling, or discharge"),
    (r"\b(shortness\s+of\s+breath|breathless(?:ness)?|difficulty\s+breathing|chest\s+pain|chest\s+tightness)\b", "Shortness of breath or chest discomfort"),
    (r"\b(dizz(?:y|iness)|fainting|lightheaded(?:ness)?|syncope|severe\s+weakness)\b", "Dizziness, fainting, or weakness"),
    (r"\b(persistent\s+vomit(?:ing)?|vomit(?:ing)?|nausea|unable\s+to\s+(?:eat|drink|keep\s+fluids))\b", "Persistent nausea or vomiting"),
    (r"\b(difficulty\s+urinating|pain\s+urinating|unable\s+to\s+pass\s+urine|burning\s+urine)\b", "Pain or difficulty passing urine"),
)

_SYMPTOM_ALERT_PATTERN = re.compile(
    r"\b(fever|chills|temp(?:erature)?|pain|hurt(?:ing|s)?|worse|worsening|bleed(?:ing)?|"
    r"swelling|pus|ooz(?:e|ing)|redness|breathless(?:ness)?|shortness\s+of\s+breath|"
    r"chest\s+pain|dizz(?:y|iness)|faint(?:ing)?|vomit(?:ing)?|nausea|unwell|sick|"
    r"not\s+feeling\s+well|having\s+trouble|problem(?:s)?|infection|discomfort)\b",
    re.I,
)

_NEGATION_WINDOW_RE = re.compile(
    r"\b(no|not|never|none|nothing|neither|without|deny|denies|free\s+of)\b",
    re.I,
)

_WELLBEING_REASSURANCE_RE = re.compile(
    r"\b(all\s+good|doing\s+(?:fine|well|good|great)|feel(?:ing)?\s+(?:fine|well|good|better|much\s+better)|"
    r"no\s+issues|no\s+problems|no\s+symptoms|nothing\s+wrong|nothing\s+getting\s+worse)\b",
    re.I,
)


# --- Pydantic Schemas for Structured LLM Outputs ---

class MedicationItem(BaseModel):
    name: str
    dosage: str = ""
    frequency: str = ""
    duration_days: int | None = None
    instructions: str = ""


class ExtractedTaskItem(BaseModel):
    task_type: Literal["appointment", "lab_test", "dressing", "follow_up"]
    title: str
    description: str = ""
    days_after_discharge: int = Field(default=3, ge=0, le=180)
    preferred_hour: int = Field(default=10, ge=6, le=20)
    reminder_hours_before: int = Field(default=24, ge=1, le=168)
    requires_call: bool = True


class DischargeExtractionSchema(BaseModel):
    diagnosis_summary: str
    care_plan_title: str = "Post-Discharge Follow-Up Plan"
    medications: list[MedicationItem] = Field(default_factory=list)
    tasks: list[ExtractedTaskItem] = Field(default_factory=list)
    general_instructions: list[str] = Field(default_factory=list)
    sos_symptoms: list[str] = Field(
        default_factory=list,
        description=(
            "Warning / SOS / red-flag symptoms from the summary that require calling the hospital "
            "or visiting urgently (e.g., high fever, worsening pain, bleeding, wound swelling/pus, breathlessness)."
        ),
    )
    sos_check_interval_days: int = Field(default=2, ge=1, le=14)
    sos_checkin_count: int = Field(default=2, ge=0, le=5)


class CallOutcomeSchema(BaseModel):
    outcome: Literal[
        "confirmed",
        "rejected",
        "missed",
        "requested_help",
        "requested_reschedule",
        "needs_human_assistance",
        "unknown",
    ]
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    preferred_time_hint: str = ""
    concern_summary: str = ""
    reported_worsening_symptoms: bool = False
    sos_alert_triggered: bool = False
    symptom_notes: str = ""


class EscalationSummarySchema(BaseModel):
    ai_summary: str
    pending_action: str
    priority: Literal["low", "medium", "high", "critical"] = "high"


# --- LangGraph State Definitions ---

class DischargeGraphState(TypedDict, total=False):
    raw_text: str
    discharge_date: date
    known_entities: dict[str, str | None]
    allow_opus: bool
    redacted_text: str
    token_map: dict[str, str]
    extracted: dict[str, Any]
    normalized_tasks: list[dict[str, Any]]
    model_used: str


class CallOutcomeGraphState(TypedDict, total=False):
    transcript: str
    call_purpose: str
    known_entities: dict[str, str | None]
    redacted_transcript: str
    outcome: str
    confidence: float
    preferred_time_hint: str
    concern_summary: str
    reported_worsening_symptoms: bool
    sos_alert_triggered: bool
    symptom_notes: str
    model_used: str


class EscalationGraphState(TypedDict, total=False):
    trigger_type: str
    context_text: str
    known_entities: dict[str, str | None]
    redacted_context: str
    ai_summary: str
    pending_action: str
    priority: str
    model_used: str


def extract_sos_symptoms_from_text(text: str) -> list[str]:
    """Deterministically extract SOS/warning symptoms from warning/in-case-of clauses in discharge text."""
    if not text or not text.strip():
        return []
    found: list[str] = []
    seen: set[str] = set()
    for line in re.split(r"[\r\n]+|(?<=[.;])\s+", text):
        cleaned = line.strip()
        if not cleaned or not _WARNING_CUE_RE.search(cleaned):
            continue
        for pat, label in _SOS_KEYWORD_CATALOG:
            if re.search(pat, cleaned, re.I) and label not in seen:
                seen.add(label)
                found.append(label)
    return found


def build_periodic_sos_tasks(
    *,
    discharge_date: date,
    sos_symptoms: list[str],
    interval_days: int = 2,
    count: int = 2,
) -> list[dict[str, Any]]:
    """Build periodic follow_up CarePlanTask dicts checking recovery and extracted SOS warning signs."""
    clean_sos = [s.strip() for s in sos_symptoms if s and s.strip()]
    if not clean_sos or count <= 0:
        return []
    safe_interval = max(1, min(14, int(interval_days)))
    safe_count = max(1, min(5, int(count)))
    summary_clause = ", ".join(clean_sos[:5])

    tasks: list[dict[str, Any]] = []
    for idx in range(1, safe_count + 1):
        day_offset = safe_interval * idx
        due_day = discharge_date + timedelta(days=day_offset)
        due_ist = datetime.combine(due_day, time(hour=11, minute=0), tzinfo=IST)
        due_dt = due_ist.astimezone(UTC).replace(tzinfo=None)
        tasks.append(
            {
                "task_type": "follow_up",
                "title": f"Periodic Recovery & SOS Symptom Check-In (Day {day_offset})",
                "description": f"Check worsening symptoms and SOS warning signs: {summary_clause}",
                "due_at": due_dt.isoformat(),
                "reminder_hours_before": 1,
                "requires_call": True,
            }
        )
    return tasks


def detect_user_reported_symptoms(transcript: str) -> tuple[bool, bool, str]:
    """Inspect ONLY patient/caller dialogue turns to detect positive reports of worsening or SOS symptoms."""
    if not transcript or not transcript.strip():
        return False, False, ""

    caller_lines: list[str] = []
    for raw_line in transcript.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Strip optional "[HH:MM:SS ...]" prefix
        no_ts = re.sub(r"^\[[^\]]+\]\s*", "", line).strip()
        upper_head = no_ts.split(":", 1)[0].strip().upper() if ":" in no_ts else ""
        if upper_head in {"AGENT", "ASSISTANT", "SYSTEM", "TOOL CALL"}:
            continue
        if upper_head in {"USER", "USER (PATIENT)", "CALLER", "PATIENT"}:
            caller_lines.append(no_ts.split(":", 1)[1].strip())
        elif not upper_head:
            caller_lines.append(no_ts)

    matched_snippets: list[str] = []
    sos_severity = False
    for utter in caller_lines:
        # Split utterance into sub-clauses so "no fever, yes severe pain" evaluates accurately
        for clause in re.split(r"[,.;!?]|\bbut\b|\bhowever\b|\bexcept\b", utter, flags=re.I):
            c = clause.strip()
            if not c or _WELLBEING_REASSURANCE_RE.search(c):
                continue
            for match in _SYMPTOM_ALERT_PATTERN.finditer(c):
                prefix = c[max(0, match.start() - 28) : match.start()]
                if _NEGATION_WINDOW_RE.search(prefix):
                    continue
                matched_snippets.append(utter)
                token = match.group(0).lower()
                if any(
                    s in token
                    for s in ("fever", "pain", "hurt", "worse", "bleed", "swelling", "pus", "breath", "chest", "dizzy", "faint", "vomit", "infection")
                ):
                    sos_severity = True
                break

    if not matched_snippets:
        return False, False, ""
    dedup = list(dict.fromkeys(matched_snippets))
    return True, sos_severity, " | ".join(dedup)[:400]


def build_discharge_extraction_graph(pii_redactor: PIIRedactor, llm_router: LLMRouter):
    """Build LangGraph state machine: redact PII -> extract structured plan + SOS symptoms -> normalize tasks."""

    def redact_pii(state: DischargeGraphState) -> DischargeGraphState:
        res = pii_redactor.redact(
            state.get("raw_text", ""),
            known_entities=state.get("known_entities"),
            persist_map=False,
        )
        return {"redacted_text": res.redacted_text, "token_map": res.token_map}

    def extract_clinical_plan(state: DischargeGraphState) -> DischargeGraphState:
        sys_prompt = (
            "You are a hospital post-discharge follow-up scheduling & symptom check-in coordinator. "
            "This system is STRICTLY for scheduling follow-up appointments, diagnostic lab/sample tests, "
            "wound dressing changes, and periodic recovery / SOS symptom check-ins. "
            "Do NOT extract medications, prescriptions, drug names, dosages, or pill schedules (keep medications=[]). "
            "Use task_type strictly from: appointment, lab_test, dressing, follow_up. "
            "Also extract all SOS / warning / red-flag symptoms from the summary (e.g., high fever, worsening pain, "
            "wound redness/swelling/pus, unusual bleeding, breathlessness, persistent vomiting, dizziness — "
            "phrases like 'in case of...', 'call us if...', 'visit immediately if...') into `sos_symptoms`, "
            "and recommend `sos_check_interval_days` (1-7 days, default 2) and `sos_checkin_count` (default 2 when SOS signs exist). "
            "Keep task titles clean and scheduling-oriented."
        )
        user_prompt = f"Redacted Discharge Summary:\n{state['redacted_text']}"
        parsed, model_used = llm_router.invoke_structured(
            schema=DischargeExtractionSchema,
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            tier="sonnet",
            max_tokens=1500,
        )
        if not parsed.tasks and state.get("allow_opus", True):
            parsed, model_used = llm_router.invoke_structured(
                schema=DischargeExtractionSchema,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                tier="opus",
                max_tokens=1500,
            )
        dumped = parsed.model_dump(mode="json")
        # Strictly strip medication items as this platform handles follow-up scheduling only
        dumped["medications"] = []

        # Merge LLM-extracted SOS symptoms with deterministic warning-clause scanner
        merged_sos: list[str] = []
        seen_sos: set[str] = set()
        for raw_item in list(dumped.get("sos_symptoms") or []) + extract_sos_symptoms_from_text(state["redacted_text"]):
            cleaned = str(raw_item).strip()
            if cleaned and cleaned.lower() not in seen_sos:
                seen_sos.add(cleaned.lower())
                merged_sos.append(cleaned)
        dumped["sos_symptoms"] = merged_sos
        return {"extracted": dumped, "model_used": model_used}

    def normalize_tasks(state: DischargeGraphState) -> DischargeGraphState:
        base_date = state.get("discharge_date") or today_ist()
        extracted = state.get("extracted") or {}
        seen: set[tuple[str, str, int]] = set()
        normalized: list[dict[str, Any]] = []
        for item in extracted.get("tasks", []):
            if item.get("task_type") == "medication":
                continue
            key = (item["task_type"], item["title"].strip().lower(), int(item.get("days_after_discharge", 3)))
            if key in seen:
                continue
            seen.add(key)
            due_day = base_date + timedelta(days=int(item.get("days_after_discharge", 3)))
            due_ist = datetime.combine(
                due_day,
                time(hour=int(item.get("preferred_hour", 10)), minute=0),
                tzinfo=IST,
            )
            due_dt = due_ist.astimezone(UTC).replace(tzinfo=None)
            normalized.append(
                {
                    "task_type": item["task_type"],
                    "title": item["title"].strip(),
                    "description": item.get("description", ""),
                    "due_at": due_dt.isoformat(),
                    "reminder_hours_before": int(item.get("reminder_hours_before", 24)),
                    "requires_call": bool(item.get("requires_call", True)),
                }
            )
        return {"normalized_tasks": normalized}

    from langgraph.graph import END, START, StateGraph

    graph = StateGraph(DischargeGraphState)
    graph.add_node("redact_pii", redact_pii)
    graph.add_node("extract_clinical_plan", extract_clinical_plan)
    graph.add_node("normalize_tasks", normalize_tasks)
    graph.add_edge(START, "redact_pii")
    graph.add_edge("redact_pii", "extract_clinical_plan")
    graph.add_edge("extract_clinical_plan", "normalize_tasks")
    graph.add_edge("normalize_tasks", END)
    return graph.compile()


def build_call_outcome_graph(pii_redactor: PIIRedactor, llm_router: LLMRouter):
    """Build LangGraph state machine for post-call outcome and SOS symptom detection (Haiku)."""

    def redact_transcript(state: CallOutcomeGraphState) -> CallOutcomeGraphState:
        res = pii_redactor.redact(
            state.get("transcript", ""),
            known_entities=state.get("known_entities"),
            persist_map=False,
        )
        return {"redacted_transcript": res.redacted_text}

    def classify_outcome(state: CallOutcomeGraphState) -> CallOutcomeGraphState:
        transcript = (state.get("redacted_transcript") or "").strip()
        if not transcript:
            return {
                "outcome": "missed",
                "confidence": 1.0,
                "preferred_time_hint": "",
                "concern_summary": "No answer / empty transcript.",
                "reported_worsening_symptoms": False,
                "sos_alert_triggered": False,
                "symptom_notes": "",
                "model_used": "rule:empty_transcript",
            }
        sys_prompt = (
            "Classify the hospital follow-up phone call outcome strictly into one of: "
            "confirmed, rejected, missed, requested_help, requested_reschedule, needs_human_assistance, unknown.\n"
            "CRITICAL SYMPTOM & SOS ESCALATION RULE:\n"
            "- Read ONLY what the Patient/Caller/User actually reports (do NOT count the Agent's own questions when the caller answers 'No').\n"
            "- If the caller reports ANY worsening symptom, new problem, pain, fever, chills, bleeding, wound swelling/pus, "
            "breathlessness, chest discomfort, dizziness, vomiting, or distress (even if they already confirmed an appointment earlier in the call):\n"
            "  * Set `reported_worsening_symptoms=true`\n"
            "  * Set `sos_alert_triggered=true` for fever/pain/bleeding/swelling/breathing/chest/dizziness/vomiting/worsening symptoms\n"
            "  * Put their exact reported symptom statement in `symptom_notes` and `concern_summary`\n"
            "  * Classify `outcome` as `needs_human_assistance` (or `requested_help` if mild inquiry) unless they strictly refused care (`rejected`)."
        )
        user_prompt = f"Call purpose: {state.get('call_purpose', 'follow_up')}\nTranscript:\n{transcript}"
        parsed, model_used = llm_router.invoke_structured(
            schema=CallOutcomeSchema,
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            tier="haiku",
            max_tokens=900,
        )

        det_reported, det_sos, det_notes = detect_user_reported_symptoms(transcript)
        reported = bool(parsed.reported_worsening_symptoms or det_reported)
        sos_alert = bool(parsed.sos_alert_triggered or det_sos)
        outcome = parsed.outcome
        concern_summary = parsed.concern_summary
        symptom_notes = (parsed.symptom_notes or det_notes or "").strip()

        if reported and outcome in {"confirmed", "unknown"}:
            outcome = "needs_human_assistance" if sos_alert else "requested_help"
        if reported and not concern_summary:
            concern_summary = f"Patient reported symptoms during call: {symptom_notes}"

        return {
            "outcome": outcome,
            "confidence": parsed.confidence,
            "preferred_time_hint": parsed.preferred_time_hint,
            "concern_summary": concern_summary,
            "reported_worsening_symptoms": reported,
            "sos_alert_triggered": sos_alert,
            "symptom_notes": symptom_notes,
            "model_used": model_used,
        }

    from langgraph.graph import END, START, StateGraph

    graph = StateGraph(CallOutcomeGraphState)
    graph.add_node("redact_transcript", redact_transcript)
    graph.add_node("classify_outcome", classify_outcome)
    graph.add_edge(START, "redact_transcript")
    graph.add_edge("redact_transcript", "classify_outcome")
    graph.add_edge("classify_outcome", END)
    return graph.compile()


def build_escalation_summary_graph(pii_redactor: PIIRedactor, llm_router: LLMRouter):
    """Build LangGraph state machine for short nurse escalation summaries."""

    def redact_context(state: EscalationGraphState) -> EscalationGraphState:
        res = pii_redactor.redact(
            state.get("context_text", ""),
            known_entities=state.get("known_entities"),
            persist_map=False,
        )
        return {"redacted_context": res.redacted_text}

    def generate_summary(state: EscalationGraphState) -> EscalationGraphState:
        sys_prompt = (
            "Summarize this post-discharge patient escalation concisely for an oncology/ward nurse "
            "(2 sentences max for ai_summary, 1 clear imperative sentence for pending_action)."
        )
        user_prompt = (
            f"Trigger: {state.get('trigger_type', 'manual')}\n"
            f"Context:\n{state['redacted_context']}"
        )
        parsed, model_used = llm_router.invoke_structured(
            schema=EscalationSummarySchema,
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            tier="haiku",
            max_tokens=260,
        )
        return {
            "ai_summary": parsed.ai_summary,
            "pending_action": parsed.pending_action,
            "priority": parsed.priority,
            "model_used": model_used,
        }

    from langgraph.graph import END, START, StateGraph

    graph = StateGraph(EscalationGraphState)
    graph.add_node("redact_context", redact_context)
    graph.add_node("generate_summary", generate_summary)
    graph.add_edge(START, "redact_context")
    graph.add_edge("redact_context", "generate_summary")
    graph.add_edge("generate_summary", END)
    return graph.compile()
