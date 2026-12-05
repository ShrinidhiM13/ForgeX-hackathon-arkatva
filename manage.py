"""Management CLI: initialize MySQL schema, seed demo staff/slots, or run a scheduler tick."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select, text

from dischargeloop import create_app
from dischargeloop.config import load_settings
from dischargeloop.db import DatabaseManager
from dischargeloop.models import AppointmentSlot, Caregiver, Patient, SystemSetting, User
from dischargeloop.security import hash_password
from dischargeloop.services.scheduler_service import run_scheduler_tick
from dischargeloop.timezone import IST, UTC, today_ist


def init_db(db: DatabaseManager) -> None:
    """Execute schema.sql statements idempotently against the configured database."""
    sql_path = Path(__file__).resolve().parent / "schema.sql"
    raw_sql = sql_path.read_text(encoding="utf-8")
    statements = [s.strip() for s in raw_sql.split(";") if s.strip() and not s.strip().startswith("--")]
    with db.engine.begin() as conn:
        for stmt in statements:
            # Skip pure comment headers before valid SQL
            lines = [line for line in stmt.splitlines() if not line.strip().startswith("--")]
            cleaned = "\n".join(lines).strip()
            if cleaned:
                conn.execute(text(cleaned))


def seed_demo(db: DatabaseManager) -> None:
    """Seed default staff accounts, retry settings, and sample appointment slots idempotently."""
    with db.session_scope() as session:
        default_users = [
            ("admin@dischargeloop.local", "Hospital Admin", "admin", "Administration", "Admin@123"),
            ("doctor@dischargeloop.local", "Dr. Maya Nair", "doctor", "Cardiology", "Doctor@123"),
            ("nurse@dischargeloop.local", "Nurse Arjun Rao", "nurse", "Post-Discharge Care", "Nurse@123"),
        ]
        for email, name, role, dept, raw_pw in default_users:
            if not session.scalars(select(User).where(User.email == email)).first():
                session.add(
                    User(
                        email=email,
                        full_name=name,
                        role=role,
                        department=dept,
                        password_hash=hash_password(raw_pw),
                        is_active=True,
                    )
                )

        if not session.scalars(select(Patient).where(Patient.mrn == "MRN-DL-1001")).first():
            doctor = session.scalars(select(User).where(User.role == "doctor")).first()
            nurse = session.scalars(select(User).where(User.role == "nurse")).first()
            demo_patient = Patient(
                mrn="MRN-DL-1001",
                full_name="Aarav Sharma",
                phone="+916364749168",
                email="aarav.sharma@example.com",
                primary_diagnosis="Post-operative Cardiac Recovery",
                discharge_date=today_ist(),
                assigned_doctor_id=doctor.id if doctor else None,
                assigned_nurse_id=nurse.id if nurse else None,
                status="active",
            )
            session.add(demo_patient)
            session.flush()
            session.add(
                Caregiver(
                    patient_id=demo_patient.id,
                    full_name="Meera Sharma",
                    relationship_label="Spouse",
                    phone="+916364749168",
                    is_primary=True,
                    preferred_for_calls=False,
                )
            )

        for key, val, desc in [
            ("max_call_retries", "3", "Maximum automated outbound retry attempts"),
            ("retry_interval_minutes", "30", "Minutes between retry attempts"),
        ]:
            if not session.get(SystemSetting, key):
                session.add(SystemSetting(setting_key=key, setting_value=val, description=desc))

        if not session.scalars(select(AppointmentSlot)).first():
            doctor = session.scalars(select(User).where(User.role == "doctor")).first()
            base_ist = datetime.combine(
                today_ist() + timedelta(days=1),
                datetime.min.time().replace(hour=10, minute=0),
                tzinfo=IST,
            )
            for idx, (slot_type, provider, loc) in enumerate(
                [
                    ("doctor", doctor.full_name if doctor else "Dr. Maya Nair", "OPD Room 204"),
                    ("lab_test", "Central Diagnostics Lab", "Lab Wing B"),
                    ("dressing", "Wound Care Nursing Station", "Surgical Clinic 1"),
                    ("home_sample_collection", "Mobile Phlebotomy Team", "Patient Home"),
                ]
            ):
                start_utc = (base_ist + timedelta(hours=idx * 2)).astimezone(UTC).replace(tzinfo=None)
                session.add(
                    AppointmentSlot(
                        slot_type=slot_type,
                        provider_id=doctor.id if (slot_type == "doctor" and doctor) else None,
                        provider_name=provider,
                        location=loc,
                        slot_start=start_utc,
                        slot_end=start_utc + timedelta(minutes=30),
                        capacity=2,
                        booked_count=0,
                        is_available=True,
                    )
                )

        if not session.scalars(select(Patient).where(Patient.mrn == "MRN-DL-1001")).first():
            doctor = session.scalars(select(User).where(User.role == "doctor")).first()
            nurse = session.scalars(select(User).where(User.role == "nurse")).first()
            demo_patient = Patient(
                mrn="MRN-DL-1001",
                full_name="Aarav Sharma",
                phone="+916364749168",
                email="aarav.sharma@example.com",
                primary_diagnosis="Post-operative Cardiac Recovery",
                discharge_date=today_ist(),
                assigned_doctor_id=doctor.id if doctor else None,
                assigned_nurse_id=nurse.id if nurse else None,
                status="active",
            )
            session.add(demo_patient)
            session.flush()
            session.add(
                Caregiver(
                    patient_id=demo_patient.id,
                    full_name="Meera Sharma",
                    relationship_label="Spouse",
                    phone="+916364749168",
                    is_primary=True,
                    preferred_for_calls=False,
                )
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="DischargeLoop management CLI")
    parser.add_argument("command", choices=["init-db", "seed-demo", "scheduler-tick"])
    args = parser.parse_args()

    settings = load_settings()
    if args.command == "init-db":
        db = DatabaseManager(settings.database_url)
        init_db(db)
        print("Database schema initialized cleanly.")
    elif args.command == "seed-demo":
        db = DatabaseManager(settings.database_url)
        seed_demo(db)
        print("Demo users, settings, and sample appointment slots seeded.")
    elif args.command == "scheduler-tick":
        app = create_app()
        res = run_scheduler_tick(app)
        print("Scheduler tick result:", res)


if __name__ == "__main__":
    main()
