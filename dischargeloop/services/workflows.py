"""LangGraph workflows for discharge extraction, call outcome detection, and escalation summaries."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from dischargeloop.services.llm_router import LLMRouter
    from dischargeloop.services.pii_redactor import PIIRedactor
from dischargeloop.timezone import IST, UTC, today_ist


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


def build_discharge_extraction_graph(pii_redactor: PIIRedactor, llm_router: LLMRouter):
    """Build LangGraph state machine: redact PII -> extract structured plan -> normalize tasks."""

    def redact_pii(state: DischargeGraphState) -> DischargeGraphState:
        res = pii_redactor.redact(
            state.get("raw_text", ""),
            known_entities=state.get("known_entities"),
            persist_map=False,
        )
        return {"redacted_text": res.redacted_text, "token_map": res.token_map}

    def extract_clinical_plan(state: DischargeGraphState) -> DischargeGraphState:
        sys_prompt = (
            "You are a hospital post-discharge follow-up scheduling coordinator. "
            "This system is STRICTLY for scheduling follow-up appointments, diagnostic lab/sample tests, "
            "wound dressing changes, and recovery check-ins. "
            "Do NOT extract medications, prescriptions, drug names, dosages, or pill schedules (keep medications=[]). "
            "Use task_type strictly from: appointment, lab_test, dressing, follow_up. "
            "Keep task titles clean and scheduling-oriented."
        )
        user_prompt = f"Redacted Discharge Summary:\n{state['redacted_text']}"
        parsed, model_used = llm_router.invoke_structured(
            schema=DischargeExtractionSchema,
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            tier="sonnet",
            max_tokens=1400,
        )
        if not parsed.tasks and state.get("allow_opus", True):
            parsed, model_used = llm_router.invoke_structured(
                schema=DischargeExtractionSchema,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
                tier="opus",
                max_tokens=1400,
            )
        dumped = parsed.model_dump(mode="json")
        # Strictly strip medication items as this platform handles follow-up scheduling only
        dumped["medications"] = []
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
    """Build LangGraph state machine for post-call outcome classification (uses Haiku by default)."""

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
                "model_used": "rule:empty_transcript",
            }
        sys_prompt = (
            "Classify the hospital follow-up phone call outcome strictly into one of: "
            "confirmed, rejected, missed, requested_help, requested_reschedule, needs_human_assistance, unknown."
        )
        user_prompt = f"Call purpose: {state.get('call_purpose', 'follow_up')}\nTranscript:\n{transcript}"
        parsed, model_used = llm_router.invoke_structured(
            schema=CallOutcomeSchema,
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            tier="haiku",
            max_tokens=800,
        )
        return {
            "outcome": parsed.outcome,
            "confidence": parsed.confidence,
            "preferred_time_hint": parsed.preferred_time_hint,
            "concern_summary": parsed.concern_summary,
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
