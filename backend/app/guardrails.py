from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import jsonschema

# Verhoeff tables for Aadhaar checksum validation
_VERHOEFF_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
    [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
    [4, 0, 1, 2, 3, 9, 5, 6, 7, 8],
    [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2],
    [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
    [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_VERHOEFF_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
    [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
    [9, 4, 5, 3, 1, 2, 6, 8, 7, 0],
    [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5],
    [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
_AADHAAR_CTX_RE = re.compile(
    r"(?i)((?:aadha?ar|uidai)\s*(?:number|no\.?|id)?\s*[:=\-]?\s*)([0-9]{4}[\s\-]?[0-9]{4}[\s\-]?[0-9]{4})"
)
_AADHAAR_RE = re.compile(r"(?<!\d)([2-9][0-9]{3}[\s\-]?[0-9]{4}[\s\-]?[0-9]{4})(?!\d)")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:(?:\+91|91|0)[\s\-]?)?([6-9][0-9]{4}[\s\-]?[0-9]{5})(?!\d)"
)


def verhoeff_valid(number_str: str) -> bool:
    digits = re.sub(r"\D", "", number_str)
    if len(digits) != 12:
        return False
    c = 0
    for i, ch in enumerate(reversed(digits)):
        c = _VERHOEFF_D[c][_VERHOEFF_P[i % 8][int(ch)]]
    return c == 0


@dataclass
class RedactionResult:
    text: str
    count: int = 0
    categories: List[str] = field(default_factory=list)


def redact_pii(text: str) -> RedactionResult:
    """Redact phone, email, Aadhaar, and PAN before sending to providers or logs."""
    if not text:
        return RedactionResult(text=text)
    count = 0
    cats: List[str] = []

    def _mark(cat: str) -> None:
        nonlocal count
        count += 1
        if cat not in cats:
            cats.append(cat)

    def _email(_m: re.Match) -> str:
        _mark("email")
        return "[REDACTED_EMAIL]"

    out = _EMAIL_RE.sub(_email, text)

    def _aadhaar_ctx(m: re.Match) -> str:
        _mark("aadhaar")
        return f"{m.group(1)}[REDACTED_AADHAAR]"

    out = _AADHAAR_CTX_RE.sub(_aadhaar_ctx, out)

    def _aadhaar(m: re.Match) -> str:
        raw = m.group(1)
        digits = re.sub(r"\D", "", raw)
        if len(digits) == 12 and (verhoeff_valid(digits) or " " in raw or "-" in raw):
            _mark("aadhaar")
            return "[REDACTED_AADHAAR]"
        return raw

    out = _AADHAAR_RE.sub(_aadhaar, out)

    def _pan(_m: re.Match) -> str:
        _mark("pan")
        return "[REDACTED_PAN]"

    out = _PAN_RE.sub(_pan, out)

    def _phone(_m: re.Match) -> str:
        _mark("phone")
        return "[REDACTED_PHONE]"

    out = _PHONE_RE.sub(_phone, out)
    return RedactionResult(text=out, count=count, categories=cats)


def redact_messages(messages: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int, List[str]]:
    """Return a copy of messages with PII redacted in every text field."""
    sanitized: List[Dict[str, Any]] = []
    total = 0
    cats: List[str] = []

    for msg in messages:
        copy_msg = dict(msg)
        content = msg.get("content")
        if isinstance(content, str):
            res = redact_pii(content)
            copy_msg["content"] = res.text
            total += res.count
            for c in res.categories:
                if c not in cats:
                    cats.append(c)
        elif isinstance(content, list):
            parts = []
            for p in content:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    res = redact_pii(p["text"])
                    np = dict(p)
                    np["text"] = res.text
                    parts.append(np)
                    total += res.count
                    for c in res.categories:
                        if c not in cats:
                            cats.append(c)
                else:
                    parts.append(p)
            copy_msg["content"] = parts
        sanitized.append(copy_msg)

    return sanitized, total, cats


def check_blocked_topics(messages: List[Dict[str, Any]], blocked_topics: List[str]) -> Optional[str]:
    """Return matched blocked topic if any user/system message violates team policy."""
    if not blocked_topics:
        return None
    parts: List[str] = []
    for msg in messages:
        if msg.get("role") in ("user", "system"):
            c = msg.get("content")
            if isinstance(c, str):
                parts.append(c)
            elif isinstance(c, list):
                parts.extend(p.get("text", "") for p in c if isinstance(p, dict))
    haystack = " ".join(parts).lower()
    for topic in blocked_topics:
        t = (topic or "").strip().lower()
        if not t:
            continue
        if re.search(rf"(?<!\w){re.escape(t)}(?!\w)", haystack) or t in haystack:
            return topic
    return None


def validate_json_schema_output(
    response_json: Dict[str, Any], response_format: Optional[Dict[str, Any]]
) -> Tuple[bool, Optional[str]]:
    """Validate assistant text output against response_format.json_schema."""
    if not response_format or response_format.get("type") != "json_schema":
        return True, None
    schema = (response_format.get("json_schema") or {}).get("schema")
    if not schema:
        return True, None

    choices = response_json.get("choices") or []
    if not choices:
        return False, "Missing choices in provider response"
    content = (choices[0].get("message") or {}).get("content") or ""
    if not isinstance(content, str):
        return False, "Assistant content is not a string"

    cleaned = content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return False, f"Invalid JSON: {exc.msg}"

    try:
        jsonschema.validate(instance=parsed, schema=schema)
    except jsonschema.ValidationError as exc:
        path = "/".join(str(p) for p in exc.path)
        return False, f"Schema validation error at '{path}': {exc.message}"
    return True, None


def build_repair_messages(
    original_messages: List[Dict[str, Any]],
    bad_output: str,
    schema: Dict[str, Any],
    error_reason: str,
) -> List[Dict[str, Any]]:
    """Build one automatic repair retry prompt with the exact validation error."""
    return [
        *original_messages,
        {"role": "assistant", "content": bad_output},
        {
            "role": "user",
            "content": (
                f"Your previous output failed validation: {error_reason}. "
                f"Return ONLY valid JSON matching this schema with no markdown fences:\n"
                f"{json.dumps(schema)}"
            ),
        },
    ]
