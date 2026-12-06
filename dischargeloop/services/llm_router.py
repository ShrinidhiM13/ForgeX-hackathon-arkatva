"""LLM router for OpenRouter -> AWS Bedrock Claude models with Redis caching."""

from __future__ import annotations

import hashlib
import json
import os
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from pydantic import BaseModel

if TYPE_CHECKING:
    from langchain_openai import ChatOpenAI

from dischargeloop.config import Settings
from dischargeloop.services.redis_store import RedisStore

ModelTier = Literal["haiku", "sonnet", "opus"]
TModel = TypeVar("TModel", bound=BaseModel)


class LLMRouter:
    """Token-optimized Claude model router with Redis response caching (cache:llm:*)."""

    def __init__(
        self,
        settings: Settings,
        redis_store: RedisStore | None = None,
        mock_handler: Any = None,
    ) -> None:
        self.settings = settings
        self.redis_store = redis_store
        self.mock_handler = mock_handler

    def model_for_tier(self, tier: ModelTier) -> str:
        if tier == "haiku":
            return self.settings.llm_model_haiku
        if tier == "opus":
            return self.settings.llm_model_opus
        return self.settings.llm_model_sonnet

    def _build_client(self, model_name: str, temperature: float, max_tokens: int) -> ChatOpenAI:
        from langchain_openai import ChatOpenAI

        kwargs: dict[str, Any] = {
            "model": model_name,
            "base_url": self.settings.openai_base_url,
            "api_key": self.settings.openai_api_key,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "default_headers": {
                "HTTP-Referer": self.settings.app_base_url,
                "X-Title": "DischargeLoop",
            },
        }
        if "openrouter.ai" in (self.settings.openai_base_url or "").lower():
            provider_prefs: dict[str, Any] = {"data_collection": "deny"}
            if os.getenv("OPENROUTER_REQUIRE_ZDR", "").lower() in {"1", "true", "yes"}:
                provider_prefs["zdr"] = True
            kwargs["extra_body"] = {"provider": provider_prefs}

        return ChatOpenAI(**kwargs)

    @staticmethod
    def _cache_key(prefix: str, model_name: str, system_prompt: str, user_prompt: str) -> str:
        digest = hashlib.sha256(
            f"{model_name}\n{system_prompt}\n{user_prompt}".encode("utf-8")
        ).hexdigest()
        return f"cache:llm:{prefix}:{digest}"

    def invoke_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        tier: ModelTier = "haiku",
        max_tokens: int = 450,
        temperature: float = 0.1,
        cache_ttl: int = 3600,
    ) -> tuple[str, str]:
        """Generate a concise text completion with Redis caching."""
        model_name = self.model_for_tier(tier)
        cache_key = self._cache_key("txt", model_name, system_prompt, user_prompt)
        if self.redis_store and cache_ttl > 0:
            cached = self.redis_store.get_json(cache_key)
            if isinstance(cached, dict) and "text" in cached:
                return str(cached["text"]), model_name

        if self.mock_handler is not None:
            text = self.mock_handler(
                mode="text",
                model=model_name,
                tier=tier,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
        else:
            from langchain_core.messages import HumanMessage, SystemMessage

            llm = self._build_client(model_name, temperature, max_tokens)
            resp = llm.invoke(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=user_prompt),
                ]
            )
            text = str(resp.content).strip()

        if self.redis_store and cache_ttl > 0:
            self.redis_store.set_json(cache_key, {"text": text}, ttl_seconds=cache_ttl)
        return text, model_name

    def invoke_structured(
        self,
        *,
        schema: type[TModel],
        system_prompt: str,
        user_prompt: str,
        tier: ModelTier = "sonnet",
        max_tokens: int = 1200,
        temperature: float = 0.0,
        cache_ttl: int = 86400,
    ) -> tuple[TModel, str]:
        """Invoke an LLM returning a validated Pydantic object with Redis caching."""
        model_name = self.model_for_tier(tier)
        cache_key = self._cache_key(schema.__name__, model_name, system_prompt, user_prompt)
        if self.redis_store and cache_ttl > 0:
            cached = self.redis_store.get_json(cache_key)
            if isinstance(cached, dict):
                return schema.model_validate(cached), model_name

        if self.mock_handler is not None:
            raw_obj = self.mock_handler(
                mode="structured",
                schema=schema,
                model=model_name,
                tier=tier,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
            )
            parsed = raw_obj if isinstance(raw_obj, schema) else schema.model_validate(raw_obj)
        else:
            from langchain_core.messages import HumanMessage, SystemMessage

            llm = self._build_client(model_name, temperature, max_tokens)
            try:
                structured_llm = llm.with_structured_output(schema)
                parsed = structured_llm.invoke(
                    [
                        SystemMessage(content=system_prompt),
                        HumanMessage(content=user_prompt),
                    ]
                )
            except Exception:
                # Fallback JSON extraction if provider ignores tool-based structured output
                schema_json = json.dumps(schema.model_json_schema())
                resp = llm.invoke(
                    [
                        SystemMessage(
                            content=f"{system_prompt}\nRespond ONLY with valid JSON matching schema: {schema_json}"
                        ),
                        HumanMessage(content=user_prompt),
                    ]
                )
                content = str(resp.content).strip()
                if content.startswith("```"):
                    content = content.strip("`").removeprefix("json").strip()
                parsed = schema.model_validate_json(content)

        if self.redis_store and cache_ttl > 0:
            self.redis_store.set_json(cache_key, parsed.model_dump(mode="json"), ttl_seconds=cache_ttl)
        return parsed, model_name
