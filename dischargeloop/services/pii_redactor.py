"""PII Redaction tool for sanitizing clinical text before sending to LLMs."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from dischargeloop.services.redis_store import RedisStore

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[\s-]?)?(?:\(?\d{2,4}\)?[\s-]?)?\d{3,5}[\s-]?\d{4,5}(?!\d)")
_DOB_RE = re.compile(
    r"(?i)\b(?:DOB|Date of Birth|Birth\s*Date)\s*[:\-]\s*([0-9]{1,4}[/\-][0-9]{1,2}[/\-][0-9]{1,4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})"
)
_ID_RE = re.compile(
    r"(?i)\b(?:MRN|UHID|Patient\s*ID|Aadhaar|SSN|Policy\s*(?:No|Number|#)|Claim\s*ID)\s*[:\-#]*\s*([A-Z0-9\-]{4,24})"
)
_NAME_LINE_RE = re.compile(
    r"(?im)^((?:Patient|Caregiver|Attendant|Guardian)\s*Name|Name)\s*[:\-]\s*([A-Za-z][A-Za-z .'\-]{1,60})$"
)
_ADDRESS_LINE_RE = re.compile(r"(?im)^(Address|Residential\s*Address)\s*[:\-]\s*(.+)$")


@dataclass
class RedactionResult:
    """Result of PII redaction including token map and counts."""

    redacted_text: str
    token_map: dict[str, str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    redaction_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])


class PIIRedactor:
    """Deterministic PII redactor with optional Redis TTL storage under app:pii:*."""

    def __init__(self, redis_store: RedisStore | None = None, ttl_seconds: int = 3600) -> None:
        self.redis_store = redis_store
        self.ttl_seconds = ttl_seconds

    def redact(
        self,
        text: str,
        known_entities: dict[str, str | None] | None = None,
        persist_map: bool = False,
    ) -> RedactionResult:
        """Replace PII values in text with deterministic category placeholders."""
        if not text:
            return RedactionResult(redacted_text="")

        value_to_token: dict[str, str] = {}
        token_map: dict[str, str] = {}
        counts: dict[str, int] = {}

        def make_token(category: str, original: str) -> str:
            clean = original.strip()
            if not clean:
                return original
            if clean in value_to_token:
                return value_to_token[clean]
            idx = counts.get(category, 0) + 1
            counts[category] = idx
            token = f"[PII_{category}_{idx}]"
            value_to_token[clean] = token
            token_map[token] = clean
            return token

        working = text

        # 1. Replace explicit known entity strings first (longest first to avoid partial hits)
        if known_entities:
            items = [
                (cat, val.strip())
                for cat, val in known_entities.items()
                if val and val.strip() and len(val.strip()) >= 3
            ]
            for cat, val in sorted(items, key=lambda x: len(x[1]), reverse=True):
                norm_cat = cat.upper().replace(" ", "_")
                pattern = re.compile(re.escape(val), re.IGNORECASE)
                working = pattern.sub(lambda m, c=norm_cat: make_token(c, m.group(0)), working)

        # 2. Structured header fields (Name, Address, DOB, IDs)
        working = _NAME_LINE_RE.sub(
            lambda m: f"{m.group(1)}: {make_token('NAME', m.group(2))}",
            working,
        )
        working = _ADDRESS_LINE_RE.sub(
            lambda m: f"{m.group(1)}: {make_token('ADDRESS', m.group(2))}",
            working,
        )
        working = _DOB_RE.sub(
            lambda m: m.group(0).replace(m.group(1), make_token("DOB", m.group(1))),
            working,
        )
        working = _ID_RE.sub(
            lambda m: m.group(0).replace(m.group(1), make_token("ID", m.group(1))),
            working,
        )

        # 3. Emails and phone numbers
        working = _EMAIL_RE.sub(lambda m: make_token("EMAIL", m.group(0)), working)
        working = _PHONE_RE.sub(
            lambda m: make_token("PHONE", m.group(0)) if sum(ch.isdigit() for ch in m.group(0)) >= 8 else m.group(0),
            working,
        )

        result = RedactionResult(redacted_text=working, token_map=token_map, counts=counts)
        if persist_map and self.redis_store and token_map:
            self.redis_store.set_json(
                f"app:pii:{result.redaction_id}",
                token_map,
                ttl_seconds=self.ttl_seconds,
            )
        return result

    def restore(self, text: str, token_map: dict[str, str] | None = None, redaction_id: str | None = None) -> str:
        """Restore redacted tokens using an explicit token_map or Redis-backed map."""
        mapping = dict(token_map or {})
        if not mapping and redaction_id and self.redis_store:
            stored = self.redis_store.get_json(f"app:pii:{redaction_id}")
            if isinstance(stored, dict):
                mapping = stored
        restored = text
        for token, original in mapping.items():
            restored = restored.replace(token, original)
        return restored
