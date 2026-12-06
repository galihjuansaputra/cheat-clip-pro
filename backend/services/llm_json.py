"""One JSON-in/JSON-out LLM call for the follow-up analysis passes, on any configured provider."""

import asyncio
import json
import re
from typing import Any, Dict, List, Optional

from backend.services import gemini_quota

PASS_SYSTEM = (
    "You are a senior short-form video editor. Follow the instructions exactly and "
    "answer with one valid JSON object only, no prose and no code fences."
)


def parse_json_object(text: str) -> Optional[Dict[str, Any]]:
    clean = (text or "").strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```[a-zA-Z]*\n?", "", clean)
        clean = re.sub(r"\n?```$", "", clean).strip()
    for candidate in (clean, re.sub(r",\s*([\]}])", r"\1", clean)):
        try:
            data = json.loads(candidate)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    m = re.search(r"\{[\s\S]*\}", clean)
    if m:
        try:
            data = json.loads(re.sub(r",\s*([\]}])", r"\1", m.group(0)))
            return data if isinstance(data, dict) else None
        except ValueError:
            return None
    return None


async def call_llm_json(
    prompt: str,
    *,
    provider: str,
    gemini_client: Any = None,
    gemini_models: Optional[List[str]] = None,
    openrouter_key: str = "",
    openrouter_model: str = "",
    custom_base_url: str = "",
    custom_api_key: str = "",
    custom_model: str = "",
    timeout: float = 90.0,
    max_tokens: int = 4096,
) -> Optional[Dict[str, Any]]:
    """Return the model's JSON object, or None when every attempt failed."""
    if provider == "openrouter":
        from backend.services.openrouter_service import analyze_with_openrouter
        try:
            return await analyze_with_openrouter(
                api_key=openrouter_key, model_name=openrouter_model, prompt=prompt,
                timeout=timeout, max_tokens=max_tokens, system=PASS_SYSTEM, return_raw=True,
            )
        except Exception:
            return None

    if provider == "openai_compatible":
        from backend.services.openai_compatible_service import analyze_with_openai_compatible
        try:
            return await analyze_with_openai_compatible(
                api_key=custom_api_key, base_url=custom_base_url, model_name=custom_model,
                prompt=prompt, timeout=timeout, system=PASS_SYSTEM, return_raw=True, max_tokens=max_tokens,
            )
        except Exception:
            return None

    if gemini_client is None:
        return None
    from google.genai import types

    for model in gemini_quota.available(gemini_models or []):
        config_kwargs: Dict[str, Any] = {
            "response_mime_type": "application/json",
            "temperature": 0.2,
            "max_output_tokens": max_tokens,
            "system_instruction": PASS_SYSTEM,
        }
        if "2.5" in model or "thinking" in model:
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        try:
            resp = await asyncio.wait_for(
                asyncio.to_thread(
                    gemini_client.models.generate_content,
                    model=model, contents=prompt,
                    config=types.GenerateContentConfig(**config_kwargs),
                ),
                timeout=timeout,
            )
        except Exception as e:
            err = str(e)
            if gemini_quota.is_quota_error(err):
                gemini_quota.mark_exhausted(model, err)
                continue
            if gemini_quota.is_auth_error(err):
                return None
            continue
        data = parse_json_object(getattr(resp, "text", "") or "")
        if data is not None:
            return data
    return None
