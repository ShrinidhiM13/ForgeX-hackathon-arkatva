"""Tests for LangGraph workflows, PII sanitization before LLM calls, tier routing, and caching."""

from __future__ import annotations

from datetime import date

from dischargeloop.services.llm_router import LLMRouter
from dischargeloop.services.pii_redactor import PIIRedactor
from dischargeloop.services.workflows import (
    build_call_outcome_graph,
    build_discharge_extraction_graph,
    build_escalation_summary_graph,
)


def test_discharge_graph_redacts_pii_uses_sonnet_and_caches(test_context):
    app = test_context["app"]
    llm_calls = test_context["llm_calls"]
    pii = app.extensions["pii_redactor"]
    router = app.extensions["llm_router"]

    graph = build_discharge_extraction_graph(pii, router)
    payload = {
        "raw_text": "Patient Name: Rohan Mehta\nPhone: +919876543210\nTake Amoxicillin and visit wound clinic.",
        "discharge_date": date(2026, 12, 5),
        "known_entities": {"name": "Rohan Mehta", "phone": "+919876543210"},
        "allow_opus": False,
    }
    res1 = graph.invoke(payload)
    assert len(res1["normalized_tasks"]) == 3
    assert res1["model_used"] == "anthropic/claude-sonnet-5.5"
    # Verify raw PII never reached the LLM prompt
    assert "Rohan Mehta" not in llm_calls[-1]["user_prompt"]
    assert "+919876543210" not in llm_calls[-1]["user_prompt"]

    # Second identical call hits Redis cache:llm:* without calling LLM again
    prev_count = len(llm_calls)
    res2 = graph.invoke(payload)
    assert len(llm_calls) == prev_count
    assert len(res2["normalized_tasks"]) == 3


def test_call_outcome_and_escalation_graphs_use_haiku(test_context):
    app = test_context["app"]
    llm_calls = test_context["llm_calls"]
    pii: PIIRedactor = app.extensions["pii_redactor"]
    router: LLMRouter = app.extensions["llm_router"]

    outcome_graph = build_call_outcome_graph(pii, router)
    out = outcome_graph.invoke(
        {
            "transcript": "Yes, I will be there for my appointment, I confirm.",
            "call_purpose": "appointment_reminder",
            "known_entities": {"name": "Rohan Mehta"},
        }
    )
    assert out["outcome"] == "confirmed"
    assert llm_calls[-1]["tier"] == "haiku"

    esc_graph = build_escalation_summary_graph(pii, router)
    esc = esc_graph.invoke(
        {
            "trigger_type": "patient_help_request",
            "context_text": "Rohan Mehta reported mild fever and asked for nurse help.",
            "known_entities": {"name": "Rohan Mehta"},
        }
    )
    assert esc["ai_summary"]
    assert esc["pending_action"]
    assert llm_calls[-1]["tier"] == "haiku"


def test_discharge_graph_auto_falls_back_to_opus_when_sonnet_extracts_zero_tasks(test_context):
    app = test_context["app"]
    pii: PIIRedactor = app.extensions["pii_redactor"]
    calls: list[str] = []

    def fallback_mock(*, mode: str, model: str, tier: str, system_prompt: str, user_prompt: str, schema=None):
        calls.append(tier)
        if tier == "sonnet":
            return {
                "diagnosis_summary": "Ambiguous clinical note",
                "care_plan_title": "Draft Plan",
                "medications": [],
                "tasks": [],
                "general_instructions": [],
            }
        return {
            "diagnosis_summary": "Resolved post-op note",
            "care_plan_title": "Post-Op Follow-Up",
            "medications": [],
            "tasks": [
                {
                    "task_type": "follow_up",
                    "title": "Clinic Review",
                    "description": "Routine check",
                    "days_after_discharge": 3,
                    "preferred_hour": 10,
                    "reminder_hours_before": 24,
                    "requires_call": True,
                }
            ],
            "general_instructions": [],
        }

    router = LLMRouter(
        settings=app.extensions["settings"],
        redis_store=app.extensions["redis_store"],
        mock_handler=fallback_mock,
    )
    graph = build_discharge_extraction_graph(pii, router)
    res = graph.invoke(
        {
            "raw_text": "Brief discharge summary requiring deeper clinical extraction.",
            "discharge_date": date(2026, 12, 6),
        }
    )
    assert calls == ["sonnet", "opus"]
    assert res["model_used"] == "anthropic/claude-opus-5.5"
    assert len(res["normalized_tasks"]) == 1
