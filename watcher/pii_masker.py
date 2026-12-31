"""Deterministic PII Masker — masks emails, phone numbers, and customer names
BEFORE sending any logs or database text to an LLM.
"""

from __future__ import annotations

import re

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+?880|01)\d[\d\s\-]{7,12}\d")


class PIIMasker:
    def __init__(self, extra_names: list[str] | None = None) -> None:
        self._to_token: dict[str, str] = {}
        self._email_seq = 0
        self._phone_seq = 0
        self._name_seq = 0
        for name in (extra_names or []):
            cleaned = name.strip()
            if len(cleaned) >= 2:
                self._register_name(cleaned)

    def _register_name(self, name: str) -> str:
        key = f"name:{name.lower()}"
        if key not in self._to_token:
            self._name_seq += 1
            self._to_token[key] = f"[CUSTOMER_{self._name_seq}]"
        return self._to_token[key]

    def mask(self, text: str) -> str:
        if not text:
            return text

        def _rep_email(m: re.Match[str]) -> str:
            val = m.group(0)
            key = f"email:{val.lower()}"
            if key not in self._to_token:
                self._email_seq += 1
                self._to_token[key] = f"[EMAIL_{self._email_seq}]"
            return self._to_token[key]

        def _rep_phone(m: re.Match[str]) -> str:
            val = m.group(0)
            key = f"phone:{re.sub(r'[^0-9]', '', val)}"
            if key not in self._to_token:
                self._phone_seq += 1
                self._to_token[key] = f"[PHONE_{self._phone_seq}]"
            return self._to_token[key]

        out = EMAIL_RE.sub(_rep_email, text)
        out = PHONE_RE.sub(_rep_phone, out)
        # Replace registered names (case-insensitive)
        for key, tok in list(self._to_token.items()):
            if key.startswith("name:"):
                raw_name = key[5:]
                out = re.sub(re.escape(raw_name), tok, out, flags=re.IGNORECASE)
        return out
