"""MCP server and shared tool functions for DischargeLoop clinical & voice agents."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

from dischargeloop.models import CarePlan, CarePlanTask, Patient
from dischargeloop.services.appointment_service import (
    book_appointment,
    find_available_slots,
    reschedule_appointment,
)
from dischargeloop.services.pii_redactor import PIIRedactor


def tool_check_available_slots(
    session: Session,
    appointment_type: str = "doctor",
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return available appointment slots serialized for MCP/voice/LangGraph tools."""
    slots = find_available_slots(session, appointment_type=appointment_type, limit=limit)
    return [s.to_dict() for s in slots]


def tool_book_appointment(
    session: Session,
    *,
    patient_id: int,
    slot_id: int,
    appointment_type: str,
    care_plan_task_id: int | None = None,
    booking_source: str = "voice",
) -> dict[str, Any]:
    """Book an appointment slot and return confirmation details."""
    appt = book_appointment(
        session,
        patient_id=patient_id,
        slot_id=slot_id,
        appointment_type=appointment_type,
        care_plan_task_id=care_plan_task_id,
        booking_source=booking_source,
        status="confirmed",
    )
    return appt.to_dict()


def tool_reschedule_appointment(
    session: Session,
    *,
    appointment_id: int,
    new_slot_id: int,
    booking_source: str = "voice",
    reason: str = "Patient requested new slot during voice call",
) -> dict[str, Any]:
    """Reschedule an existing appointment to a new available slot."""
    appt = reschedule_appointment(
        session,
        appointment_id=appointment_id,
        new_slot_id=new_slot_id,
        booking_source=booking_source,
        reason=reason,
    )
    return appt.to_dict()


def tool_get_patient_care_plan(session: Session, patient_id: int) -> dict[str, Any]:
    """Fetch active/approved care plan tasks for a patient."""
    patient = session.get(Patient, patient_id)
    if not patient:
        return {"error": f"Patient {patient_id} not found"}
    plan = session.scalars(
        select(CarePlan)
        .where(CarePlan.patient_id == patient_id)
        .order_by(CarePlan.id.desc())
    ).first()
    tasks = list(
        session.scalars(
            select(CarePlanTask)
            .where(CarePlanTask.patient_id == patient_id)
            .order_by(CarePlanTask.due_at.asc())
        ).all()
    )
    return {
        "patient_id": patient.id,
        "mrn": patient.mrn,
        "status": patient.status,
        "care_plan": {
            "id": plan.id,
            "title": plan.title,
            "status": plan.status,
            "summary": plan.summary,
        }
        if plan
        else None,
        "tasks": [
            {
                "id": t.id,
                "task_type": t.task_type,
                "title": t.title,
                "due_at": t.due_at.isoformat(),
                "status": t.status,
                "approval_status": t.approval_status,
            }
            for t in tasks
        ],
    }


def tool_redact_pii(text: str) -> dict[str, Any]:
    """Redact PII from arbitrary text via PIIRedactor."""
    result = PIIRedactor().redact(text)
    return {"redacted_text": result.redacted_text, "counts": result.counts}


def build_mcp_server(db_manager_getter) -> MCPServer:
    """Create an MCPServer instance wired to the active DatabaseManager."""
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("DischargeLoop-MCP")

    @server.tool()
    def check_slots(appointment_type: str = "doctor", limit: int = 5) -> list[dict[str, Any]]:
        """Check available appointment slots by type (doctor, lab_test, dressing, home_sample_collection)."""
        with db_manager_getter().session_scope() as session:
            return tool_check_available_slots(session, appointment_type=appointment_type, limit=limit)

    @server.tool()
    def book_slot(
        patient_id: int,
        slot_id: int,
        appointment_type: str,
        care_plan_task_id: int | None = None,
    ) -> dict[str, Any]:
        """Book an available appointment slot for a patient."""
        with db_manager_getter().session_scope() as session:
            return tool_book_appointment(
                session,
                patient_id=patient_id,
                slot_id=slot_id,
                appointment_type=appointment_type,
                care_plan_task_id=care_plan_task_id,
                booking_source="mcp",
            )

    @server.tool()
    def reschedule_slot(appointment_id: int, new_slot_id: int, reason: str = "Rescheduled via MCP") -> dict[str, Any]:
        """Reschedule an existing patient appointment to a new available slot."""
        with db_manager_getter().session_scope() as session:
            return tool_reschedule_appointment(
                session,
                appointment_id=appointment_id,
                new_slot_id=new_slot_id,
                booking_source="mcp",
                reason=reason,
            )

    @server.tool()
    def get_care_plan(patient_id: int) -> dict[str, Any]:
        """Retrieve care plan summary and tasks for a patient."""
        with db_manager_getter().session_scope() as session:
            return tool_get_patient_care_plan(session, patient_id=patient_id)

    @server.tool()
    def redact_pii(text: str) -> dict[str, Any]:
        """Redact personally identifiable information from clinical text."""
        return tool_redact_pii(text)

    return server


class LazyMCPServer:
    """Defer importing/constructing the MCP SDK server until first attribute access."""

    def __init__(self, db_manager_getter) -> None:
        self._getter = db_manager_getter
        self._instance: Any = None

    def _resolve(self):
        if self._instance is None:
            self._instance = build_mcp_server(self._getter)
        return self._instance

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve(), name)
