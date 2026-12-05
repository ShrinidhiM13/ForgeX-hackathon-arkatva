"""Tests for enterprise collapsible sidebar navigation, RBAC links, and nested active states."""

from __future__ import annotations

from html.parser import HTMLParser
import io

import fitz
from sqlalchemy import select

from dischargeloop.models import CarePlan, Patient


class _SidebarNavParser(HTMLParser):
    """Extract sidebar presence, nav links, and active state from rendered HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.has_sidebar = False
        self.has_collapse_btn = False
        self.has_mobile_open = False
        self.has_tooltip_el = False
        self._in_sidebar = False
        self._sidebar_depth = 0
        self._current_link: dict | None = None
        self.nav_links: list[dict] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        el_id = attr_map.get("id")
        if el_id == "app-sidebar":
            self.has_sidebar = True
            self._in_sidebar = True
            self._sidebar_depth = 1
        elif self._in_sidebar:
            self._sidebar_depth += 1

        if el_id == "sidebar-collapse-btn":
            self.has_collapse_btn = True
        if el_id == "mobile-sidebar-open":
            self.has_mobile_open = True
        if el_id == "sidebar-tooltip":
            self.has_tooltip_el = True

        if self._in_sidebar and tag == "a" and attr_map.get("data-nav-link") == "true":
            self._current_link = {
                "href": attr_map.get("href"),
                "active": attr_map.get("aria-current") == "page",
                "tooltip": attr_map.get("data-sb-tooltip"),
                "text_parts": [],
            }

    def handle_data(self, data: str) -> None:
        if self._current_link is not None:
            cleaned = data.strip()
            if cleaned:
                self._current_link["text_parts"].append(cleaned)

    def handle_endtag(self, tag: str) -> None:
        if self._current_link is not None and tag == "a":
            self._current_link["label"] = " ".join(self._current_link.pop("text_parts"))
            self.nav_links.append(self._current_link)
            self._current_link = None

        if self._in_sidebar:
            self._sidebar_depth -= 1
            if self._sidebar_depth <= 0:
                self._in_sidebar = False


def _parse_sidebar(html: str) -> _SidebarNavParser:
    parser = _SidebarNavParser()
    parser.feed(html)
    return parser


def _login(client, email: str) -> None:
    resp = client.post("/login", data={"email": email, "password": "pass123"}, follow_redirects=False)
    assert resp.status_code == 302


def _create_care_plan(client, patient_id: int) -> int:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Follow-up in 5 days, CBC lab in 3 days.")
    pdf_bytes = doc.tobytes()
    doc.close()

    resp = client.post(
        "/doctor/discharge/new",
        data={"patient_id": str(patient_id), "pdf_file": (io.BytesIO(pdf_bytes), "plan.pdf")},
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert resp.status_code == 302


def test_login_page_omits_authenticated_sidebar(test_context):
    client = test_context["client"]
    resp = client.get("/login")
    assert resp.status_code == 200
    parsed = _parse_sidebar(resp.get_data(as_text=True))
    assert not parsed.has_sidebar
    assert parsed.nav_links == []


def test_role_based_sidebar_links_and_controls(test_context):
    client = test_context["client"]

    # Admin sees all 8 navigation items + sidebar controls
    _login(client, "admin@test.local")
    admin_html = client.get("/admin/dashboard").get_data(as_text=True)
    admin_nav = _parse_sidebar(admin_html)
    assert admin_nav.has_sidebar
    assert admin_nav.has_collapse_btn
    assert admin_nav.has_mobile_open
    assert admin_nav.has_tooltip_el
    assert [link["label"] for link in admin_nav.nav_links] == [
        "Admin",
        "Doctor",
        "Nurse",
        "Patients",
        "Discharge Summary",
        "Appointments",
        "Voice Calls",
        "Escalations",
    ]
    assert all(link["tooltip"] == link["label"] for link in admin_nav.nav_links)
    assert "Admin User" in admin_html
    assert "Sign out" in admin_html

    # Doctor does not see Admin or Nurse workspace links
    _login(client, "doc@test.local")
    doc_nav = _parse_sidebar(client.get("/doctor/dashboard").get_data(as_text=True))
    assert [link["label"] for link in doc_nav.nav_links] == [
        "Doctor",
        "Patients",
        "Discharge Summary",
        "Appointments",
        "Voice Calls",
        "Escalations",
    ]

    # Nurse does not see Admin, Doctor, or Discharge Summary links
    _login(client, "nurse@test.local")
    nurse_nav = _parse_sidebar(client.get("/nurse/dashboard").get_data(as_text=True))
    assert [link["label"] for link in nurse_nav.nav_links] == [
        "Nurse",
        "Patients",
        "Appointments",
        "Voice Calls",
        "Escalations",
    ]


def test_active_navigation_state_across_all_and_nested_routes(test_context):
    client = test_context["client"]
    db = test_context["db"]

    with db.session_scope() as s:
        patient_id = s.scalars(select(Patient)).first().id

    _login(client, "doc@test.local")
    _create_care_plan(client, patient_id)
    with db.session_scope() as s:
        plan_id = s.scalars(select(CarePlan).order_by(CarePlan.id.desc())).first().id

    # Admin routes + nested routes
    _login(client, "admin@test.local")
    expected_admin_active = [
        ("/admin/dashboard", ["Admin"]),
        ("/doctor/dashboard", ["Doctor"]),
        ("/nurse/dashboard", ["Nurse"]),
        ("/patients", ["Patients"]),
        (f"/patients/{patient_id}", ["Patients"]),
        ("/doctor/discharge/new", ["Discharge Summary"]),
        (f"/doctor/care-plans/{plan_id}", ["Discharge Summary"]),
        ("/appointments", ["Appointments"]),
        ("/calls", ["Voice Calls"]),
        ("/nurse/escalations", ["Escalations"]),
    ]
    for path, expected_labels in expected_admin_active:
        resp = client.get(path)
        assert resp.status_code == 200, f"Failed GET {path}"
        parsed = _parse_sidebar(resp.get_data(as_text=True))
        active_labels = [link["label"] for link in parsed.nav_links if link["active"]]
        assert active_labels == expected_labels, f"Wrong active nav for {path}: {active_labels}"

    # Nurse viewing nested care-plan route falls back to Patients; /nurse/escalations highlights only Escalations
    _login(client, "nurse@test.local")
    for path, expected_labels in [
        (f"/doctor/care-plans/{plan_id}", ["Patients"]),
        ("/nurse/escalations", ["Escalations"]),
        ("/nurse/dashboard", ["Nurse"]),
    ]:
        resp = client.get(path)
        assert resp.status_code == 200
        parsed = _parse_sidebar(resp.get_data(as_text=True))
        active_labels = [link["label"] for link in parsed.nav_links if link["active"]]
        assert active_labels == expected_labels, f"Wrong nurse active nav for {path}: {active_labels}"
