"""Tests for PII redaction, Redis ACL prefix enforcement, and PyMuPDF PDF extraction."""

from __future__ import annotations

import fitz
import pytest

from dischargeloop.services.pdf_service import extract_text_from_pdf_bytes
from dischargeloop.services.pii_redactor import PIIRedactor
from dischargeloop.services.redis_store import RedisACLError, RedisStore


def test_pii_redactor_and_restore():
    store = RedisStore(redis_uri="", allowed_prefixes=("cache:", "app:"))
    redactor = PIIRedactor(redis_store=store)
    raw = (
        "Patient Name: Rohan Mehta\n"
        "DOB: 1988-05-12\n"
        "MRN: MRN-1001\n"
        "Phone: +91 9876543210\n"
        "Email: rohan.mehta@example.com\n"
        "Address: 42 MG Road, Bengaluru\n"
        "Clinical note: Continue Amoxicillin 500mg for 5 days and wound dressing in 2 days."
    )
    res = redactor.redact(
        raw,
        known_entities={"name": "Rohan Mehta", "phone": "+91 9876543210", "mrn": "MRN-1001"},
        persist_map=True,
    )
    assert "Rohan Mehta" not in res.redacted_text
    assert "9876543210" not in res.redacted_text
    assert "rohan.mehta@example.com" not in res.redacted_text
    assert "MRN-1001" not in res.redacted_text
    assert "1988-05-12" not in res.redacted_text
    assert "42 MG Road, Bengaluru" not in res.redacted_text
    assert "Amoxicillin 500mg" in res.redacted_text

    restored = redactor.restore(res.redacted_text, redaction_id=res.redaction_id)
    assert "Rohan Mehta" in restored
    assert "rohan.mehta@example.com" in restored


def test_redis_acl_prefix_enforcement():
    store = RedisStore(redis_uri="", allowed_prefixes=("cache:", "app:"))
    store.set_value("cache:test", "1", ttl_seconds=10)
    store.set_value("app:test", "2", ttl_seconds=10)
    assert store.get_value("cache:test") == "1"
    assert store.get_value("app:test") == "2"

    with pytest.raises(RedisACLError):
        store.set_value("forbidden:key", "boom")


def test_pymupdf_pdf_extraction():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Discharge Summary: Appendectomy.\nFollow up in 7 days for suture removal.")
    pdf_bytes = doc.tobytes()
    doc.close()

    extracted = extract_text_from_pdf_bytes(pdf_bytes)
    assert extracted.page_count == 1
    assert "Appendectomy" in extracted.text
    assert "suture removal" in extracted.text
