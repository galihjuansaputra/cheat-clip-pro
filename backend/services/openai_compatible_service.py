import ipaddress
import json
import logging
import os
import re
from typing import Optional, Any, Dict, List
from urllib.parse import urlparse

import httpx

from backend.schemas.analyze import VideoAnalysis
from backend.security import mask_sensitive_text
from backend.services.system_service import is_server_environment

logger = logging.getLogger("cheatclip.openai_compatible")

DEFAULT_CUSTOM_BASE_URL = "http://localhost:5000/v1"
DEFAULT_CUSTOM_MODEL = "gpt-4o-mini"

SYSTEM_INSTRUCTION = (
    "You are an expert viral video clipper and AI retention analyst. "
    "Analyze the provided video transcript and select the highest engagement clips. "
    "Strict rules:\n"
    "1. STRICT ZERO-TRANSLATION RULE: Output titles, key_quotes, and summary in the EXACT SAME LANGUAGE as the video transcript.\n"
    "2. ZERO FIRST-PERSON PRONOUNS: Never use 'I', 'me', 'my', 'aku', 'saya' in titles or suggestions. "
    "Attribute the quote or insight to the speaker/host by name or use third-person objective framing.\n"
    "3. You MUST respond ONLY with a valid JSON object matching this schema:\n"
    "{\n"
    '  "summary": "1-2 sentence video summary in the exact transcript language, followed by 2-4 hashtags",\n'
    '  "clips": [\n'
    "    {\n"
    '      "title": "Snappy title under 8 words attributing speaker",\n'
    '      "start_line": 12,\n'
    '      "end_line": 19,\n'
    '      "start_time": 10.0,\n'
    '      "end_time": 45.0,\n'
    '      "hook_time": 12.0,\n'
    '      "virality_score": 92,\n'
    '      "key_quotes": ["quote 1", "quote 2"],\n'
    '      "title_suggestion": "Alternative viral hook title",\n'
    '      "caption_suggestion": "Social media post caption",\n'
    '      "hashtag_suggestion": "#hashtag1 #hashtag2",\n'
    '      "standalone": true,\n'
    '      "story_complete": true,\n'
    '      "hook_opening": "Why the first 3 seconds hook viewers",\n'
    '      "payoff_closing": "How the clip lands"\n'
    "    }\n"
    "  ]\n"
    "}"
)


def _validate_endpoint_host(parsed_url) -> None:
    """Blocks SSRF targets (cloud metadata & loopback/link-local) in server/Docker mode."""
    if not is_server_environment():
        return
    if os.environ.get("ALLOW_PRIVATE_AI_ENDPOINTS", "").strip().lower() == "true":
        return
    host = (parsed_url.hostname or "").strip().lower()
    if not host:
        raise ValueError("Invalid custom Base URL: missing hostname.")
    if host in ("localhost", "metadata.google.internal", "metadata"):
        raise ValueError("Private/metadata endpoints are blocked in server mode.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_reserved or ip.is_unspecified:
            raise ValueError("Private/internal IP endpoints are blocked in server mode.")
    except ValueError as exc:
        if "blocked in server mode" in str(exc):
            raise
        # Hostname (not a raw IP literal) — allowed
        return


def normalize_models_url(base_url: str) -> str:
    """Builds a full /models URL from a user-supplied Base URL.

    Unlike :func:`normalize_chat_completions_url`, an empty value is rejected
    because the model-scan endpoint must always target an explicit endpoint.
    Accepts ``http://host:port/v1``, ``http://host:port/v1/chat/completions``
    and ``http://host:port/v1/models``.
    """
    base = (base_url or "").strip()
    if not base:
        raise ValueError("Custom Base URL is required to scan models.")

    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            "Invalid custom Base URL. It must start with http:// or https:// "
            f"(got: {base[:120]})."
        )
    _validate_endpoint_host(parsed)

    trimmed = base.rstrip("/")
    if trimmed.endswith("/chat/completions"):
        trimmed = trimmed[: -len("/chat/completions")].rstrip("/")
    if trimmed.endswith("/models"):
        return trimmed
    return f"{trimmed}/models"


def _custom_headers(api_key: str, accept: str) -> Dict[str, str]:
    headers = {"Accept": accept}
    clean_key = (api_key or "").strip()
    if clean_key:
        headers["Authorization"] = f"Bearer {clean_key}"
    return headers


def _extract_model_ids(data: Any) -> List[str]:
    """Extracts model IDs from common OpenAI-compatible /models payloads."""
    raw_items: List[Any] = []
    if isinstance(data, dict):
        for key in ("data", "models"):
            value = data.get(key)
            if isinstance(value, list):
                raw_items = value
                break
    elif isinstance(data, list):
        raw_items = data

    models: List[str] = []
    for item in raw_items:
        if isinstance(item, str):
            model_id = item.strip()
        elif isinstance(item, dict):
            value = item.get("id") or item.get("name") or item.get("model") or ""
            model_id = str(value).strip() if value else ""
        else:
            continue

        if model_id and model_id not in models:
            models.append(model_id)

    models.sort(key=str.lower)
    return models


def normalize_chat_completions_url(base_url: str) -> str:
    """Builds a full /chat/completions URL from a user-supplied Base URL.

    Accepts both ``http://host:port/v1`` and an already-complete
    ``http://host:port/v1/chat/completions`` value.
    """
    base = (base_url or DEFAULT_CUSTOM_BASE_URL).strip() or DEFAULT_CUSTOM_BASE_URL
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            "Invalid custom Base URL. It must start with http:// or https:// "
            f"(got: {base[:120]})."
        )
    _validate_endpoint_host(parsed)

    trimmed = base.rstrip("/")
    if trimmed.endswith("/chat/completions"):
        return trimmed
    return f"{trimmed}/chat/completions"


def _format_error_body(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            error = parsed.get("error")
            if isinstance(error, dict) and error.get("message"):
                text = str(error["message"])
            elif isinstance(error, str):
                text = error
    except Exception:
        pass
    return mask_sensitive_text(text)[:400] or "Unknown error"


def _raise_if_api_error(data: Dict[str, Any]) -> None:
    if not isinstance(data, dict):
        return
    error = data.get("error")
    if not error:
        return
    if isinstance(error, dict):
        message = error.get("message") or json.dumps(error)
    else:
        message = str(error)
    raise RuntimeError(
        f"OpenAI-compatible API Error: {mask_sensitive_text(str(message))[:400]}"
    )


def _extract_delta_text(chunk: Dict[str, Any]) -> str:
    """Extracts text from a streaming chat-completion chunk (delta format)."""
    choices = chunk.get("choices") if isinstance(chunk, dict) else None
    if not choices:
        return ""

    choice = choices[0] if isinstance(choices[0], dict) else {}
    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
    if isinstance(delta.get("content"), str):
        return delta["content"]

    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    if isinstance(message.get("content"), str):
        return message["content"]

    return choice.get("text") if isinstance(choice.get("text"), str) else ""


def _extract_full_text(data: Dict[str, Any]) -> str:
    """Extracts text from a non-streaming chat-completion response."""
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices") or []
    if not choices:
        return ""

    choice = choices[0] if isinstance(choices[0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    if isinstance(message.get("content"), str):
        return message["content"]
    return choice.get("text") if isinstance(choice.get("text"), str) else ""


def _extract_json_object(content: str) -> Dict[str, Any]:
    """Robustly extracts the JSON object from an LLM text response."""
    text = (content or "").strip()
    if not text:
        raise ValueError("OpenAI-compatible endpoint returned empty message content.")

    for candidate in (text, re.sub(r",\s*([\]}])", r"\1", text)):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
    if fence_match:
        fenced = fence_match.group(1).strip()
        try:
            parsed = json.loads(re.sub(r",\s*([\]}])", r"\1", fenced))
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            text = fenced

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        snippet = re.sub(r",\s*([\]}])", r"\1", text[start:end + 1])
        try:
            parsed = json.loads(snippet)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

    # Recover complete clip objects from truncated JSON output
    last_brace = text.rfind("}")
    if last_brace != -1 and '"clips"' in text[:last_brace + 1]:
        repaired = text[:last_brace + 1]
        if not repaired.endswith("]}"):
            repaired += "}" if repaired.endswith("]") else "\n]}"
        repaired = re.sub(r",\s*([\]}])", r"\1", repaired)
        try:
            parsed = json.loads(repaired)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

    raise ValueError(
        f"Could not parse valid JSON from OpenAI-compatible output: {mask_sensitive_text(text)[:200]}..."
    )


async def analyze_with_openai_compatible(
    api_key: str,
    base_url: str,
    model_name: str,
    prompt: str,
    timeout: float = 120.0,
    system: Optional[str] = None,
    return_raw: bool = False,
    max_tokens: int = 16384,
):
    """Executes a structured JSON video analysis request against a custom
    OpenAI-compatible endpoint using the standard /chat/completions contract.

    The response is consumed as an SSE stream (``stream: true``) when the server
    honours it; plain JSON responses are still supported as a fallback.
    """
    endpoint = normalize_chat_completions_url(base_url)
    selected_model = (model_name or DEFAULT_CUSTOM_MODEL).strip() or DEFAULT_CUSTOM_MODEL

    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream, application/json",
    }
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    # NOTE: response_format is intentionally omitted because many self-hosted
    # OpenAI-compatible servers reject it; the system prompt already enforces
    # strict JSON output and the parser is tolerant of prose/code fences.
    payload = {
        "model": selected_model,
        "messages": [
            {"role": "system", "content": system or SYSTEM_INSTRUCTION},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": max_tokens,
        "stream": True,
    }

    content_parts: List[str] = []

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("POST", endpoint, headers=headers, json=payload) as resp:
                if resp.status_code != 200:
                    raw = await resp.aread()
                    raise RuntimeError(
                        f"OpenAI-compatible API Error ({resp.status_code}): {_format_error_body(raw)}"
                    )

                content_type = (resp.headers.get("content-type") or "").lower()
                if "application/json" in content_type:
                    raw = await resp.aread()
                    data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
                    _raise_if_api_error(data)
                    content_parts.append(_extract_full_text(data))
                else:
                    raw_lines: List[str] = []
                    async for line in resp.aiter_lines():
                        if line is None:
                            continue
                        raw_lines.append(line)
                        stripped = line.strip()
                        if not stripped or stripped.startswith(":"):
                            continue
                        if not stripped.startswith("data:"):
                            continue

                        data_str = stripped[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue

                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue

                        _raise_if_api_error(chunk)
                        content_parts.append(_extract_delta_text(chunk))

                    if not any(content_parts):
                        # Some minimal servers ignore `stream: true` and reply with a
                        # regular JSON document without advertising application/json.
                        joined = "\n".join(raw_lines).strip()
                        if joined:
                            try:
                                data = json.loads(joined)
                                _raise_if_api_error(data)
                                content_parts.append(_extract_full_text(data))
                            except json.JSONDecodeError:
                                pass
    except (httpx.TimeoutException, httpx.TransportError) as exc:
        raise RuntimeError(f"OpenAI-compatible endpoint connection error: {mask_sensitive_text(str(exc))}") from exc

    content = "".join(part for part in content_parts if part).strip()
    if not content:
        raise ValueError("OpenAI-compatible endpoint returned empty message content.")

    parsed_dict = _extract_json_object(content)
    # return_raw=True returns the JSON object for non-analysis passes (ranking, polishing).
    return parsed_dict if return_raw else VideoAnalysis.model_validate(parsed_dict)


async def fetch_custom_models(
    api_key: str,
    base_url: str,
    timeout: float = 20.0,
) -> List[str]:
    """Fetches model IDs from an OpenAI-compatible ``/models`` endpoint."""
    endpoint = normalize_models_url(base_url)
    headers = _custom_headers(api_key, "application/json")

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(endpoint, headers=headers)
    except httpx.TimeoutException as exc:
        raise RuntimeError(
            f"OpenAI-compatible models request timed out after {timeout:.0f}s."
        ) from exc
    except httpx.TransportError as exc:
        raise RuntimeError(
            "OpenAI-compatible models endpoint connection error: "
            f"{mask_sensitive_text(str(exc))}"
        ) from exc

    if resp.status_code != 200:
        raise RuntimeError(
            f"OpenAI-compatible models API Error ({resp.status_code}): "
            f"{_format_error_body(resp.content)}"
        )

    try:
        data = json.loads(resp.text or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(
            "OpenAI-compatible /models returned a non-JSON response: "
            f"{mask_sensitive_text(resp.text.strip())[:200]}"
        ) from exc

    return _extract_model_ids(data)


async def test_custom_model(
    api_key: str,
    base_url: str,
    model_name: str,
    timeout: float = 45.0,
) -> None:
    """Sends a tiny chat completion request to verify an endpoint/model is live.

    Raises ``ValueError`` for invalid input and ``RuntimeError`` for upstream
    failures, timeouts, or API-level error payloads.
    """
    model = (model_name or "").strip()
    if not model:
        raise ValueError("Model name is required to test the endpoint.")

    clean_base = (base_url or "").strip()
    if not clean_base:
        raise ValueError("Custom Base URL is required to test the endpoint.")

    endpoint = normalize_chat_completions_url(clean_base)
    headers = _custom_headers(api_key, "text/event-stream, application/json")
    headers["Content-Type"] = "application/json"

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 5,
        "temperature": 0,
        "stream": False,
    }

    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
    except httpx.TimeoutException as exc:
        raise RuntimeError(
            f"OpenAI-compatible test request timed out after {timeout:.0f}s."
        ) from exc
    except httpx.TransportError as exc:
        raise RuntimeError(
            "OpenAI-compatible test endpoint connection error: "
            f"{mask_sensitive_text(str(exc))}"
        ) from exc

    if resp.status_code != 200:
        raise RuntimeError(
            f"OpenAI-compatible test API Error ({resp.status_code}): "
            f"{_format_error_body(resp.content)}"
        )

    content_type = (resp.headers.get("content-type") or "").lower()
    text = resp.text or ""

    if "application/json" in content_type:
        try:
            data = json.loads(text or "{}")
        except json.JSONDecodeError:
            # HTTP 200 is sufficient for a ping unless the body explicitly
            # reports an API-level error.
            return
        _raise_if_api_error(data)
        return

    # Some minimal servers ignore `stream: false` and reply with SSE anyway.
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        data_str = stripped[5:].strip()
        if not data_str or data_str == "[DONE]":
            continue
        try:
            chunk = json.loads(data_str)
        except json.JSONDecodeError:
            continue
        _raise_if_api_error(chunk)

