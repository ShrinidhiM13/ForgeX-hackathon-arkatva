"""Centralized role-aware navigation definitions and active-route resolution."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from flask import url_for


@dataclass(frozen=True)
class NavItem:
    """Single navigation destination inside a sidebar section."""

    key: str
    label: str
    endpoint: str
    icon: str
    roles: tuple[str, ...]
    active_endpoints: tuple[str, ...] = ()
    fallback_endpoints: tuple[str, ...] = ()


@dataclass(frozen=True)
class NavSection:
    """Logical group of sidebar navigation items sharing a restrained accent."""

    key: str
    label: str
    accent: str
    items: tuple[NavItem, ...]


CATEGORY_STYLES: dict[str, dict[str, str]] = {
    "teal": {
        "dot": "bg-teal-500",
        "section_text": "text-slate-500",
        "active_classes": "bg-teal-50 text-teal-900 font-semibold",
        "active_icon": "text-teal-600",
        "active_bar": "bg-teal-600",
    },
    "sky": {
        "dot": "bg-sky-500",
        "section_text": "text-slate-500",
        "active_classes": "bg-sky-50 text-sky-900 font-semibold",
        "active_icon": "text-sky-600",
        "active_bar": "bg-sky-600",
    },
    "indigo": {
        "dot": "bg-indigo-500",
        "section_text": "text-slate-500",
        "active_classes": "bg-indigo-50 text-indigo-900 font-semibold",
        "active_icon": "text-indigo-600",
        "active_bar": "bg-indigo-600",
    },
}


NAV_SECTIONS: tuple[NavSection, ...] = (
    NavSection(
        key="workspaces",
        label="Workspaces",
        accent="teal",
        items=(
            NavItem(
                key="admin_dashboard",
                label="Admin",
                endpoint="admin.dashboard",
                icon="shield_check",
                roles=("admin",),
                active_endpoints=("admin.dashboard",),
            ),
            NavItem(
                key="doctor_dashboard",
                label="Doctor",
                endpoint="doctor.dashboard",
                icon="stethoscope",
                roles=("doctor", "admin"),
                active_endpoints=("doctor.dashboard",),
            ),
            NavItem(
                key="nurse_dashboard",
                label="Nurse",
                endpoint="nurse.dashboard",
                icon="clipboard_heart",
                roles=("nurse", "admin"),
                active_endpoints=("nurse.dashboard",),
            ),
        ),
    ),
    NavSection(
        key="clinical_care",
        label="Clinical Care",
        accent="sky",
        items=(
            NavItem(
                key="patients",
                label="Patients",
                endpoint="patients.list_patients",
                icon="users",
                roles=("admin", "doctor", "nurse"),
                active_endpoints=("patients.list_patients", "patients.patient_detail"),
                fallback_endpoints=("doctor.review_care_plan",),
            ),
            NavItem(
                key="discharge_summary",
                label="Discharge Summary",
                endpoint="doctor.new_discharge",
                icon="document_text",
                roles=("doctor", "admin"),
                active_endpoints=("doctor.new_discharge", "doctor.review_care_plan"),
            ),
            NavItem(
                key="appointments",
                label="Appointments",
                endpoint="patients.appointments_index",
                icon="calendar",
                roles=("admin", "doctor", "nurse"),
                active_endpoints=("patients.appointments_index",),
            ),
        ),
    ),
    NavSection(
        key="outreach_triage",
        label="Outreach & Triage",
        accent="indigo",
        items=(
            NavItem(
                key="voice_calls",
                label="Voice Calls",
                endpoint="patients.calls_index",
                icon="phone_call",
                roles=("admin", "doctor", "nurse"),
                active_endpoints=("patients.calls_index",),
            ),
            NavItem(
                key="escalations",
                label="Escalations",
                endpoint="nurse.escalations_index",
                icon="alert_triangle",
                roles=("admin", "doctor", "nurse"),
                active_endpoints=("nurse.escalations_index",),
            ),
        ),
    ),
)


def user_initials(full_name: str | None) -> str:
    """Return up to two uppercase initials for the user avatar badge."""
    parts = [part for part in (full_name or "").strip().split() if part]
    if not parts:
        return "U"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return f"{parts[0][0]}{parts[-1][0]}".upper()


def build_navigation_for_user(user: Any, current_endpoint: str | None) -> list[dict[str, Any]]:
    """Build role-filtered navigation sections with resolved URLs and active flags."""
    if not user:
        return []

    role = getattr(user, "role", None)
    visible_sections: list[tuple[NavSection, list[NavItem]]] = []
    primary_match_found = False

    for section in NAV_SECTIONS:
        items = [item for item in section.items if role in item.roles]
        if not items:
            continue
        for item in items:
            targets = item.active_endpoints or (item.endpoint,)
            if current_endpoint and current_endpoint in targets:
                primary_match_found = True
        visible_sections.append((section, items))

    result: list[dict[str, Any]] = []
    for section, items in visible_sections:
        style = CATEGORY_STYLES.get(section.accent, CATEGORY_STYLES["teal"])
        rendered_items: list[dict[str, Any]] = []
        for item in items:
            targets = item.active_endpoints or (item.endpoint,)
            is_active = bool(current_endpoint and current_endpoint in targets)
            if not is_active and not primary_match_found and current_endpoint:
                is_active = current_endpoint in item.fallback_endpoints
            rendered_items.append(
                {
                    "key": item.key,
                    "label": item.label,
                    "href": url_for(item.endpoint),
                    "icon": item.icon,
                    "is_active": is_active,
                }
            )
        result.append(
            {
                "key": section.key,
                "label": section.label,
                "style": style,
                "items": rendered_items,
            }
        )
    return result
