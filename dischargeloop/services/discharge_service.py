"""Discharge summary ingestion (form/PDF), AI care-plan generation, and approval workflow."""

from __future__ import annotations

import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session
from werkzeug.utils import secure_filename

from dischargeloop.config import Settings
from dischargeloop.models import (
    CarePlan,
    CarePlanTask,
    DischargeSummary,
    Patient,
    VoiceCall,
    utcnow,
)
from dischargeloop.services.cache_service import invalidate_patient_cache
from dischargeloop.services.llm_router import LLMRouter
from dischargeloop.services.pdf_service import extract_text_from_pdf_bytes
from dischargeloop.services.pii_redactor import PIIRedactor
from dischargeloop.services.redis_store import RedisStore
from dischargeloop.services.scheduler_service import schedule_calls_for_care_plan
from dischargeloop.services.timeline_service import log_timeline_event
from dischargeloop.timezone import today_ist


def create_discharge_and_generate_plan(
    session: Session,
    *,
    patient_id: int,
    author_id: int | None,
    settings: Settings,
    pii_redactor: PIIRedactor,
    llm_router: LLMRouter,
    source_type: str = "form",
    raw_text: str = "",
    pdf_bytes: bytes | None = None,
    original_filename: str | None = None,
    notes: str | None = None,
    allow_opus: bool = True,
) -> tuple[DischargeSummary, CarePlan]:
    """Ingest discharge form or PDF, redact PII, run LangGraph extraction, and draft care plan."""
    patient = session.get(Patient, patient_id)
    if not patient:
        raise ValueError(f"Patient {patient_id} not found.")

    storage_path = None
    clean_filename = None
    extracted_text = raw_text.strip()

    if source_type == "pdf":
        if not pdf_bytes:
            raise ValueError("PDF file bytes are required when source_type='pdf'.")
        pdf_res = extract_text_from_pdf_bytes(pdf_bytes)
        extracted_text = pdf_res.text
        clean_filename = secure_filename(original_filename or "discharge_summary.pdf")
        os.makedirs(settings.upload_dir, exist_ok=True)
        unique_name = f"{patient_id}_{uuid.uuid4().hex[:8]}_{clean_filename}"
        dest = Path(settings.upload_dir) / unique_name
        dest.write_bytes(pdf_bytes)
        storage_path = str(dest)
    elif not extracted_text:
        raise ValueError("Discharge summary text cannot be empty.")

    from dischargeloop.services.workflows import build_discharge_extraction_graph

    graph = build_discharge_extraction_graph(pii_redactor, llm_router)
    result = graph.invoke(
        {
            "raw_text": extracted_text,
            "discharge_date": patient.discharge_date or today_ist(),
            "known_entities": {
                "name": patient.full_name,
                "phone": patient.phone,
                "email": patient.email,
                "mrn": patient.mrn,
                "address": patient.address,
            },
            "allow_opus": allow_opus,
        }
    )

    extracted_payload: dict[str, Any] = result.get("extracted") or {}
    normalized_tasks: list[dict[str, Any]] = result.get("normalized_tasks") or []

    summary = DischargeSummary(
        patient_id=patient.id,
        author_id=author_id,
        source_type=source_type,
        original_filename=clean_filename,
        storage_path=storage_path,
        raw_text=extracted_text,
        redacted_text=result.get("redacted_text", ""),
        extracted_json=extracted_payload,
        model_used=result.get("model_used"),
        approval_status="pending_review",
        notes=notes,
    )
    session.add(summary)
    session.flush()

    care_plan = CarePlan(
        patient_id=patient.id,
        discharge_summary_id=summary.id,
        title=extracted_payload.get("care_plan_title") or "Post-Discharge Care Plan",
        summary=extracted_payload.get("diagnosis_summary") or notes or "",
        medications_json=extracted_payload.get("medications") or [],
        instructions_json=extracted_payload.get("general_instructions") or [],
        status="draft",
    )
    session.add(care_plan)
    session.flush()

    for item in normalized_tasks:
        due_dt = datetime.fromisoformat(item["due_at"])
        task = CarePlanTask(
            care_plan_id=care_plan.id,
            patient_id=patient.id,
            task_type=item["task_type"],
            title=item["title"][:200],
            description=item.get("description", ""),
            due_at=due_dt,
            reminder_hours_before=int(item.get("reminder_hours_before", 24)),
            requires_call=bool(item.get("requires_call", True)),
            approval_status="pending",
            status="upcoming",
        )
        session.add(task)

    log_timeline_event(
        session,
        patient_id=patient.id,
        event_type="discharge_uploaded",
        title=f"Discharge summary processed ({source_type.upper()})",
        description=f"Generated draft care plan with {len(normalized_tasks)} extracted follow-up tasks.",
        related_entity_type="discharge_summary",
        related_entity_id=summary.id,
        actor_user_id=author_id,
    )
    session.flush()
    invalidate_patient_cache(
        patient.id,
        doctor_id=patient.assigned_doctor_id,
        nurse_id=patient.assigned_nurse_id,
    )
    return summary, care_plan


def approve_care_plan(
    session: Session,
    *,
    care_plan_id: int,
    approver_id: int,
    settings: Settings,
    redis_store: RedisStore | None = None,
    approved_task_ids: list[int] | None = None,
) -> tuple[CarePlan, list[VoiceCall]]:
    """Approve a care plan and its tasks, then auto-schedule HeyKoala calls."""
    plan = session.get(CarePlan, care_plan_id)
    if not plan:
        raise ValueError(f"CarePlan {care_plan_id} not found.")

    now = utcnow()
    plan.status = "approved"
    plan.approved_by = approver_id
    plan.approved_at = now

    summary = session.get(DischargeSummary, plan.discharge_summary_id)
    if summary:
        summary.approval_status = "approved"
        summary.approved_by = approver_id
        summary.approved_at = now

    allowed_ids = set(approved_task_ids) if approved_task_ids is not None else None
    for task in plan.tasks:
        if allowed_ids is None or task.id in allowed_ids:
            task.approval_status = "approved"
        else:
            task.approval_status = "rejected"
            task.status = "cancelled"

    log_timeline_event(
        session,
        patient_id=plan.patient_id,
        event_type="care_plan_approved",
        title=f"Care plan approved: {plan.title}",
        description="Doctor/nurse approved AI-extracted tasks and activated automated reminders.",
        related_entity_type="care_plan",
        related_entity_id=plan.id,
        actor_user_id=approver_id,
    )
    session.flush()

    scheduled_calls = schedule_calls_for_care_plan(
        session,
        care_plan_id=plan.id,
        settings=settings,
        redis_store=redis_store,
        actor_user_id=approver_id,
    )
    patient = session.get(Patient, plan.patient_id)
    invalidate_patient_cache(
        plan.patient_id,
        doctor_id=patient.assigned_doctor_id if patient else None,
        nurse_id=patient.assigned_nurse_id if patient else None,
    )
    return plan, scheduled_calls
