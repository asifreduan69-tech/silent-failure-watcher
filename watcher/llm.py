"""Swappable LLM provider for Investigator & Recovery (gemini | mock)."""

from __future__ import annotations

import json
import re
import time
from typing import Protocol, Type, TypeVar

from pydantic import BaseModel

from watcher.config import WatcherConfig

T = TypeVar("T", bound=BaseModel)


class LLMProvider(Protocol):
    def generate_structured(self, system_prompt: str, user_payload: str, schema: Type[T]) -> T: ...


def _strip_fences(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


class GeminiLLMProvider:
    def __init__(self, api_key: str, model_name: str, *, max_attempts: int = 3) -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY must be set in .env when LLM_PROVIDER=gemini.")
        from google import genai
        from google.genai import types

        self._client = genai.Client(api_key=api_key)
        self._types = types
        self.model_name = model_name
        self.max_attempts = max_attempts

    def generate_structured(self, system_prompt: str, user_payload: str, schema: Type[T]) -> T:
        delay = 0.5
        last_exc: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                resp = self._client.models.generate_content(
                    model=self.model_name,
                    contents=user_payload,
                    config=self._types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        temperature=0.0,
                        max_output_tokens=600,
                        response_mime_type="application/json",
                        response_schema=schema,
                    ),
                )
                raw = _strip_fences(resp.text or "")
                return schema.model_validate(json.loads(raw))
            except Exception as exc:
                last_exc = exc
                if attempt >= self.max_attempts:
                    break
                time.sleep(delay)
                delay *= 2.0
        assert last_exc is not None
        raise last_exc


def create_llm_provider(config: WatcherConfig) -> LLMProvider | None:
    if config.llm_provider == "gemini" and config.gemini_api_key:
        return GeminiLLMProvider(config.gemini_api_key, config.gemini_model)
    return None
