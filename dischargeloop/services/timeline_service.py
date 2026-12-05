"""Unified patient care timeline logger and query helpers."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from dischargeloop.models import PatientTimelineEvent, utcnow


def log_timeline_event(
    session: Session,
    *,
    patient_id: int,
    event_type: str,
    title: str,
    description: str | None = None,
    related_entity_type: str | None = None,
    related_entity_id: int | None = None,
    actor_user_id: int | None = None,
    metadata: dict[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> PatientTimelineEvent:
    """Append an event to the chronological patient care timeline."""
    event = PatientTimelineEvent(
        patient_id=patient_id,
        event_type=event_type,
        title=title[:200],
        description=description,
        related_entity_type=related_entity_type,
        related_entity_id=related_entity_id,
        actor_user_id=actor_user_id,
        metadata_json=metadata,
        occurred_at=occurred_at or utcnow(),
    )
    session.add(event)
    return event


def get_patient_timeline(
    session: Session,
    patient_id: int,
    limit: int = 100,
) -> list[PatientTimelineEvent]:
    """Return patient care timeline events in chronological order (newest first or ascending)."""
    stmt = (
        select(PatientTimelineEvent)
        .where(PatientTimelineEvent.patient_id == patient_id)
        .order_by(PatientTimelineEvent.occurred_at.desc(), PatientTimelineEvent.id.desc())
        .limit(limit)
    )
    return list(session.scalars(stmt).all())
