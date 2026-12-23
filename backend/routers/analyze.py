import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import re
import time
from typing import List, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Header
from fastapi.responses import StreamingResponse, JSONResponse
from google import genai
from google.genai import types
from pathlib import Path

from backend.config import (
    TEMP_DIR,
    UPLOADS_DIR,
    compute_audio_energy_heatmap,
    get_video_file_metadata,
    logger,
    transcribe_local_video_file,
)
from backend.schemas.analyze import (
    AnalyzeRequest,
    AnalyzeResponse,
    CustomModelTestRequest,
    HeatmapPoint,
    TranscriptLine,
    VideoAnalysis,
    ViralClip,
)
from backend.services.ai_service import (
    KNOWN_FLASH_MODELS,
    compute_clip_targets,
    find_uncovered_intervals,
    get_flash_models_for_key,
    list_available_gemini_models,
    merge_and_deduplicate_clips,
    split_transcript_into_windows,
    synthesize_fallback_clips,
)
from backend.services.openrouter_service import (
    fetch_openrouter_available_models,
    get_openrouter_fallback_chain,
    analyze_with_openrouter,
)
from backend.services.openai_compatible_service import (
    analyze_with_openai_compatible,
    fetch_custom_models,
    test_custom_model,
)
from backend.security import mask_sensitive_text
from backend.services import gemini_quota
from backend.services.clip_passes import apply_polish, apply_rank, build_polish_prompt, build_rank_prompt
from backend.services.llm_json import call_llm_json
from backend.services.clip_boundaries import (
    apply_boundary_guards,
    order_by_quality,
    parse_compacted_lines,
)
from backend.services.scene_signals import (
    TAG_LEGEND,
    annotate_transcript,
    apply_signal_scores,
    detect_scene_cuts,
    features_for_lines,
    format_prompt_line,
    heatmap_from_profile,
    read_audio_profile,
    signals_enabled,
)
from backend.services.gdrive_service import (
    download_google_drive_video,
    is_google_drive_url,
)
from backend.services.system_service import (
    is_server_environment,
    is_update_allowed,
)
from backend.services.youtube_service import (
    download_youtube_audio_file,
    fetch_transcript,
    fetch_video_metadata,
    get_supadata_keys,
    get_supadata_usage_data,
    get_youtube_oembed_title,
)
from backend.utils.heatmap import get_average_heatmap_value
from backend.utils.proxy import get_proxy_url
from backend.utils.sse import _sse
from backend.utils.text import (
    detect_transcript_language,
    validate_transcript_language,
    extract_video_id,
    lowercase_hashtags_in_string,
    parse_manual_subtitles,
    sanitize_first_person_title,
    is_twitch_url,
    extract_twitch_info,
    get_twitch_canonical_url,
    canonical_video_url,
)


_YT_IO_EXECUTOR = ThreadPoolExecutor(max_workers=24, thread_name_prefix="yt-io")


async def _fetch_metadata_with_keepalive(
    canonical_url: str,
    proxy: Optional[str],
    cookies: Optional[str],
    stage: str,
    detail_prefix: str,
    message_prefix: str,
    out_state: dict,
    timeout_sec: int = 25,
):
    """Run fetch_video_metadata in a worker thread while streaming SSE keepalive events."""
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(
        loop.run_in_executor(_YT_IO_EXECUTOR, fetch_video_metadata, canonical_url, proxy, cookies)
    )
    start_ts = asyncio.get_event_loop().time()
    while not task.done():
        done, _ = await asyncio.wait([task], timeout=1.5)
        if not done:
            elapsed = int(asyncio.get_event_loop().time() - start_ts)
            if elapsed >= timeout_sec:
                task.cancel()
                out_state["timed_out"] = True
                return
            step_prog = min(90, 30 + elapsed * 3)
            overall_prog = min(22, 8 + int(elapsed * 0.6))
            yield _sse({
                "step": 1,
                "keepalive": True,
                "step_progress": step_prog,
                "overall_progress": overall_prog,
                "stage": stage,
                "detail": f"{detail_prefix} ({elapsed}s)...",
                "elapsed": elapsed,
                "message": f"{message_prefix} ({elapsed}s)...",
            })
    out_state["metadata"] = task.result()


async def _run_step3_task_with_timeout(
    fn,
    args: tuple,
    progress_queue: asyncio.Queue,
    out_state: dict,
    timeout_sec: float,
    timeout_message: str,
    initial_stage: str,
    initial_detail: str,
    initial_step_pct: int,
    initial_overall_pct: int,
    heartbeat_interval: float = 2.0,
):
    """Run a blocking Step 3 task in the dedicated I/O pool with SSE heartbeats and a hard timeout."""
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(loop.run_in_executor(_YT_IO_EXECUTOR, fn, *args))
    start_ts = loop.time()
    last_emit_ts = start_ts
    last_evt = {
        "step": 3,
        "step_progress": initial_step_pct,
        "overall_progress": initial_overall_pct,
        "stage": initial_stage,
        "detail": initial_detail,
        "message": initial_detail,
    }

    while not task.done():
        try:
            evt = await asyncio.wait_for(progress_queue.get(), timeout=0.2)
            last_evt = {
                "step_progress": evt.get("step_progress", last_evt["step_progress"]),
                "overall_progress": evt.get("overall_progress", last_evt["overall_progress"]),
                "stage": evt.get("stage", last_evt["stage"]),
                "detail": evt.get("detail", last_evt["detail"]),
            }
            last_emit_ts = loop.time()
            yield _sse(evt)
        except asyncio.TimeoutError:
            now = loop.time()
            elapsed = int(now - start_ts)
            if elapsed >= timeout_sec:
                task.cancel()
                out_state["error"] = TimeoutError(timeout_message)
                return
            if now - last_emit_ts >= heartbeat_interval:
                last_emit_ts = now
                base_detail = str(last_evt["detail"]).rstrip(".")
                yield _sse({
                    "step": 3,
                    "keepalive": True,
                    "step_progress": last_evt["step_progress"],
                    "overall_progress": last_evt["overall_progress"],
                    "stage": last_evt["stage"],
                    "detail": f"{base_detail} ({elapsed}s)...",
                    "message": f"{base_detail} ({elapsed}s)...",
                })

    while not progress_queue.empty():
        yield _sse(progress_queue.get_nowait())

    try:
        out_state["result"] = await task
    except Exception as exc:
        out_state["error"] = exc


def _as_bool(value, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("false", "no", "0"):
            return False
        if low in ("true", "yes", "1"):
            return True
    return default


def _as_line_number(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return -1


def _clip_quality_fields(get) -> dict:
    """Line numbers and quality judgements the AI returns with each clip."""
    return {
        "start_line": _as_line_number(get("start_line", -1)),
        "end_line": _as_line_number(get("end_line", -1)),
        "standalone": _as_bool(get("standalone", True)),
        "story_complete": _as_bool(get("story_complete", True)),
        "hook_opening": str(get("hook_opening", "") or ""),
        "payoff_closing": str(get("payoff_closing", "") or ""),
    }


def _format_parsed_dict(data: dict, channel: str, lang_code: str) -> dict:
    raw_clips = data.get("clips") or []
    formatted_clips = []
    for c in raw_clips:
        if not isinstance(c, dict):
            continue
        title = sanitize_first_person_title(str(c.get('title', '')), channel, lang=lang_code)
        title_sug = sanitize_first_person_title(str(c.get('title_suggestion', '')), channel, lang=lang_code)
        formatted_clips.append({
            **_clip_quality_fields(c.get),
            "title": title,
            "start_time": float(c.get('start_time', 0.0) or 0.0),
            "end_time": float(c.get('end_time', 0.0) or 0.0),
            "hook_time": float(c.get('hook_time')) if c.get('hook_time') is not None else None,
            "virality_score": int(c.get('virality_score', 0) or 0),
            "key_quotes": c.get('key_quotes') if isinstance(c.get('key_quotes'), list) else [],
            "title_suggestion": title_sug,
            "caption_suggestion": str(c.get('caption_suggestion', '') or ''),
            "hashtag_suggestion": str(c.get('hashtag_suggestion', '') or ''),
        })
    return {
        "summary": str(data.get("summary", "") or ""),
        "clips": formatted_clips
    }


def parse_lenient_json_analysis(raw_text: str, channel: str = "", lang_code: str = "en") -> Optional[dict]:
    """Robust parser that extracts and repairs structured analysis even if truncated, unescaped, or containing trailing commas."""
    if not raw_text or not raw_text.strip():
        return None
    
    clean_text = raw_text.strip()
    if clean_text.startswith("```"):
        clean_text = re.sub(r"^```[a-zA-Z]*\n?", "", clean_text)
        clean_text = re.sub(r"\n?```$", "", clean_text)
    clean_text = clean_text.strip()

    # 1. Standard json parse
    try:
        data = json.loads(clean_text)
        if isinstance(data, dict):
            return _format_parsed_dict(data, channel, lang_code)
    except Exception:
        pass

    # 2. Fix trailing commas (e.g. [...,])
    try:
        no_trailing_commas = re.sub(r',\s*([\]}])', r'\1', clean_text)
        data = json.loads(no_trailing_commas)
        if isinstance(data, dict):
            return _format_parsed_dict(data, channel, lang_code)
    except Exception:
        pass

    # 3. Truncated JSON repair (recovers clips when output was cut off mid-response)
    try:
        last_brace_idx = clean_text.rfind("}")
        if last_brace_idx != -1:
            truncated_candidate = clean_text[:last_brace_idx + 1]
            if '"clips"' in truncated_candidate:
                if not truncated_candidate.endswith("]}"):
                    if truncated_candidate.endswith("]"):
                        truncated_candidate += "}"
                    else:
                        truncated_candidate += "\n]}"
                truncated_candidate = re.sub(r',\s*([\]}])', r'\1', truncated_candidate)
                data = json.loads(truncated_candidate)
                if isinstance(data, dict):
                    return _format_parsed_dict(data, channel, lang_code)
    except Exception:
        pass

    # 4. Lenient Regex-based Clip Extraction (recovers individual clips even with corrupted JSON syntax)
    try:
        clips_list = []
        summary_match = re.search(r'"summary"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', clean_text)
        summary = summary_match.group(1).encode().decode('unicode_escape') if summary_match else ""

        raw_clip_blocks = re.findall(r'\{[^{}]*?"(?:title|start_time|start_line)"[^{}]*?\}', clean_text, re.DOTALL)
        for block in raw_clip_blocks:
            try:
                clip_obj = json.loads(block)
            except Exception:
                title_m = re.search(r'"title"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', block)
                start_m = re.search(r'"start_time"\s*:\s*([\d\.]+)', block)
                end_m = re.search(r'"end_time"\s*:\s*([\d\.]+)', block)
                hook_m = re.search(r'"hook_time"\s*:\s*([\d\.]+)', block)
                score_m = re.search(r'"virality_score"\s*:\s*(\d+)', block)
                sug_m = re.search(r'"title_suggestion"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', block)
                cap_m = re.search(r'"caption_suggestion"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', block)
                tag_m = re.search(r'"hashtag_suggestion"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', block)
                quotes_m = re.findall(r'"([^"\\]*(?:\\.[^"\\]*)*)"', block)
                sline_m = re.search(r'"start_line"\s*:\s*(\d+)', block)
                eline_m = re.search(r'"end_line"\s*:\s*(\d+)', block)
                standalone_m = re.search(r'"standalone"\s*:\s*(true|false)', block)
                complete_m = re.search(r'"story_complete"\s*:\s*(true|false)', block)

                clip_obj = {
                    "start_line": int(sline_m.group(1)) if sline_m else -1,
                    "end_line": int(eline_m.group(1)) if eline_m else -1,
                    "standalone": standalone_m.group(1) != "false" if standalone_m else True,
                    "story_complete": complete_m.group(1) != "false" if complete_m else True,
                    "title": title_m.group(1) if title_m else "",
                    "start_time": float(start_m.group(1)) if start_m else 0.0,
                    "end_time": float(end_m.group(1)) if end_m else 0.0,
                    "hook_time": float(hook_m.group(1)) if hook_m else None,
                    "virality_score": int(score_m.group(1)) if score_m else 75,
                    "key_quotes": quotes_m[:2] if quotes_m else [],
                    "title_suggestion": sug_m.group(1) if sug_m else "",
                    "caption_suggestion": cap_m.group(1) if cap_m else "",
                    "hashtag_suggestion": tag_m.group(1) if tag_m else "",
                }

            if (
                clip_obj.get("start_time", 0.0)
                or clip_obj.get("end_time", 0.0)
                or clip_obj.get("title")
                or _as_line_number(clip_obj.get("end_line", -1)) >= 0
            ):
                clips_list.append(clip_obj)

        if clips_list:
            return _format_parsed_dict({"summary": summary, "clips": clips_list}, channel, lang_code)
    except Exception as e:
        logger.warning(f"Lenient regex parsing error: {e}")

    return None


def compact_transcript_for_ai(
    enriched_transcript: list,
    has_heatmap: bool = False,
    max_chunk_duration: float = 12.0,
    max_words: int = 35,
    max_lines: int = 1500
) -> list:
    """
    Coalesces fragmented transcript lines (e.g. 1-2 second subtitle snippets from YouTube)
    into clean, natural sentence/phrase units while preserving exact timestamps and engagement metrics.
    Drastically reduces prompt token payload by 50-70% and prevents 504 DEADLINE_EXCEEDED timeouts.
    """
    if not enriched_transcript:
        return []
    
    compacted = []
    curr_start = None
    curr_end = None
    curr_texts = []
    curr_engagements = []
    
    for item in enriched_transcript:
        start = float(item.get('start', 0.0))
        end = float(item.get('end', start))
        text = str(item.get('text', '')).strip()
        eng = float(item.get('engagement', 0.0))
        
        if not text:
            continue
            
        if curr_start is None:
            curr_start = start
            curr_end = end
            curr_texts = [text]
            curr_engagements = [eng]
            continue
            
        duration = end - curr_start
        word_count = sum(len(t.split()) for t in curr_texts)
        silence_gap = start - curr_end
        last_text = curr_texts[-1] if curr_texts else ""
        ends_sentence = last_text.endswith(('.', '!', '?', '。', '！', '？'))
        
        should_flush = (
            duration >= max_chunk_duration or
            word_count >= max_words or
            silence_gap > 1.8 or
            (ends_sentence and duration >= 5.0)
        )
        
        if should_flush:
            combined_text = " ".join(curr_texts).strip()
            max_eng = max(curr_engagements) if curr_engagements else 0.0
            eng_str = f"|{max_eng:.2f}" if (has_heatmap and max_eng > 0) else ""
            compacted.append(f"{curr_start:.1f}|{curr_end:.1f}{eng_str} {combined_text}")
            
            curr_start = start
            curr_end = end
            curr_texts = [text]
            curr_engagements = [eng]
        else:
            curr_end = max(curr_end, end)
            curr_texts.append(text)
            curr_engagements.append(eng)
            
    if curr_texts and curr_start is not None:
        combined_text = " ".join(curr_texts).strip()
        max_eng = max(curr_engagements) if curr_engagements else 0.0
        eng_str = f"|{max_eng:.2f}" if (has_heatmap and max_eng > 0) else ""
        compacted.append(f"{curr_start:.1f}|{curr_end:.1f}{eng_str} {combined_text}")
        
    if len(compacted) > max_lines:
        logger.warning(f"Compacted transcript has {len(compacted)} lines, truncating to {max_lines}")
        compacted = compacted[:max_lines]
        
    return compacted


router = APIRouter(tags=["Analyze"])


@router.get("/api/health")
def health_check(refresh: bool = False):
    is_vercel = bool(os.environ.get("VERCEL") or os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
    keys = get_supadata_keys()
    proxy = get_proxy_url()
    has_gemini = bool(os.environ.get("GEMINI_API_KEY"))
    supadata_info = get_supadata_usage_data(force=refresh) if keys else {
        "total_keys": 0,
        "total_limit": 0,
        "total_used": 0,
        "total_remaining": 0,
        "usage_percent": 0.0,
        "active_keys": 0,
        "exhausted_keys": 0,
        "keys_detail": [],
        "status": "not_configured"
    }
    return {
        "status": "ok",
        "message": "CHEAT CLIP PRO API is active",
        "is_vercel": is_vercel,
        "is_server": is_server_environment(),
        "allow_app_updates": is_update_allowed(),
        "proxy_configured": bool(proxy),
        "gemini_env_configured": has_gemini,
        "supadata_keys_count": len(keys),
        "supadata": supadata_info
    }


@router.get("/api/supadata-usage")
def supadata_usage_endpoint(refresh: bool = False):
    """Returns real-time usage and remaining credit quota across all configured Supadata API keys."""
    return get_supadata_usage_data(force=refresh)


@router.get("/api/models")
def list_available_models(
    api_key: str = "",
    x_gemini_api_key: Optional[str] = Header(None, alias="X-Gemini-API-Key"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """Fetches list of available Gemini models using the user's API key, prioritizing Flash models (newest first).
    Accepts API key securely via X-Gemini-API-Key or Authorization Bearer header, with query parameter fallback.
    """
    token_from_auth = authorization.replace("Bearer ", "").strip() if (authorization and authorization.startswith("Bearer ")) else None
    effective_key = (x_gemini_api_key or token_from_auth or api_key or "").strip()
    models = list_available_gemini_models(effective_key)
    return {"models": models}


@router.get("/api/openrouter-models")
async def list_openrouter_models_endpoint(
    api_key: str = "",
    x_openrouter_api_key: Optional[str] = Header(None, alias="X-OpenRouter-API-Key"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """Fetches list of available OpenRouter text-based LLM models.
    Accepts API key securely via X-OpenRouter-API-Key or Authorization Bearer header, with query parameter fallback.
    """
    token_from_auth = authorization.replace("Bearer ", "").strip() if (authorization and authorization.startswith("Bearer ")) else None
    effective_key = (x_openrouter_api_key or token_from_auth or api_key or "").strip()
    models = await fetch_openrouter_available_models(effective_key)
    return {"models": models}


@router.get("/api/custom-models")
async def list_custom_models_endpoint(
    base_url: str = "",
    api_key: str = "",
    x_custom_api_key: Optional[str] = Header(None, alias="X-Custom-API-Key"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
):
    """Fetches available model IDs from an OpenAI-compatible ``/models`` endpoint.
    Accepts the optional API key via X-Custom-API-Key or Authorization Bearer header,
    with query parameter fallback.
    """
    token_from_auth = authorization.replace("Bearer ", "").strip() if (authorization and authorization.startswith("Bearer ")) else None
    effective_key = (x_custom_api_key or token_from_auth or api_key or "").strip()

    try:
        models = await fetch_custom_models(effective_key, base_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=mask_sensitive_text(str(exc)))
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=mask_sensitive_text(str(exc)))

    return {"models": models}


@router.post("/api/test-custom-model")
async def test_custom_model_endpoint(request: CustomModelTestRequest):
    """Sends a tiny chat completion request to verify a custom model is active.

    Returns HTTP 200 with a ``status`` envelope for upstream failures so the UI
    always receives the diagnostic detail (and does not trigger bulk retries).
    """
    base_url = (request.base_url or "").strip()
    model_name = (request.model or "").strip()

    if not base_url:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "Custom Base URL is required."},
        )
    if not model_name:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "Model name is required."},
        )

    started_at = time.perf_counter()
    try:
        await test_custom_model(request.api_key or "", base_url, model_name)
    except ValueError as exc:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": mask_sensitive_text(str(exc))},
        )
    except RuntimeError as exc:
        detail = mask_sensitive_text(str(exc))
        logger.warning(f"OpenAI-compatible model test failed: {detail}")
        return JSONResponse(
            status_code=200,
            content={
                "status": "error",
                "message": "Connection failed",
                "detail": detail,
            },
        )

    latency_ms = int((time.perf_counter() - started_at) * 1000)
    return {"status": "ok", "message": "Model active", "latency_ms": latency_ms}


@router.post("/api/analyze")
async def analyze_video(request: AnalyzeRequest):
    """Stream real-time progress via Server-Sent Events, then deliver the final result."""

    async def stream():
        api_provider = (request.api_provider or "gemini").lower().strip()
        gemini_key = (request.api_key or os.environ.get("GEMINI_API_KEY") or '').strip()
        openrouter_key = (request.openrouter_key or request.api_key or os.environ.get("OPENROUTER_API_KEY") or '').strip()
        custom_base_url = (request.custom_base_url or os.environ.get("CUSTOM_OPENAI_BASE_URL") or "http://localhost:5000/v1").strip()
        custom_api_key = (request.custom_api_key or os.environ.get("CUSTOM_OPENAI_API_KEY") or '').strip()
        custom_model = (request.custom_model or os.environ.get("CUSTOM_OPENAI_MODEL") or "gpt-4o-mini").strip()
        is_mock = (gemini_key.lower() == "mock") if api_provider == "gemini" else False

        # Audio/picture signals (see scene_signals): filled in wherever the media is on disk.
        use_signals = signals_enabled()
        audio_profile: List[float] = []
        heatmap_from_audio = False
        scene_cuts_task: Optional[asyncio.Task] = None

        async def _load_audio_heatmap(media_path, dur: float) -> list:
            """Loudness profile (kept for line signals) plus the 100-point heatmap derived from it."""
            nonlocal audio_profile
            if use_signals:
                audio_profile = await asyncio.to_thread(read_audio_profile, media_path)
                if audio_profile:
                    return heatmap_from_profile(audio_profile, dur)
            return await asyncio.to_thread(compute_audio_energy_heatmap, media_path, dur)

        if api_provider == "openrouter":
            if not openrouter_key:
                yield _sse({"error": "OpenRouter API Key is required. Please enter it in AI Engine Settings.", "status": 400})
                return
        elif api_provider == "openai_compatible":
            parsed_base = urlparse(custom_base_url)
            if parsed_base.scheme not in ("http", "https") or not parsed_base.netloc:
                yield _sse({"error": "Custom Base URL must be a valid http:// or https:// URL (e.g. http://localhost:5000/v1).", "status": 400})
                return
            if not custom_model:
                yield _sse({"error": "Model Name is required for an OpenAI-compatible endpoint.", "status": 400})
                return
        else:
            if not gemini_key:
                yield _sse({"error": "Gemini API Key is required. Enter it in the web interface.", "status": 400})
                return

        # ── Step 1: Detect Source Type & Extract Metadata ───────────────────
        req_clean = request.url.strip()
        is_uploaded = False
        is_gdrive = is_google_drive_url(req_clean)
        uploaded_file_path: Optional[Path] = None

        if is_gdrive:
            yield _sse({
                "step": 1,
                "step_progress": 10,
                "overall_progress": 5,
                "stage": "Connecting to Google Drive",
                "detail": "Resolving Google Drive sharing link & preparing download...",
                "message": "Connecting to Google Drive..."
            })
            loop = asyncio.get_running_loop()
            gdrive_queue: asyncio.Queue = asyncio.Queue()

            def gdrive_progress(stage: str, detail: str, step_pct: int = 30):
                loop.call_soon_threadsafe(gdrive_queue.put_nowait, {
                    "step": 1,
                    "step_progress": step_pct,
                    "overall_progress": min(22, 5 + int(step_pct * 0.17)),
                    "stage": stage,
                    "detail": detail,
                    "message": detail
                })

            try:
                task = asyncio.create_task(
                    asyncio.to_thread(download_google_drive_video, req_clean, gdrive_progress)
                )
                while not task.done():
                    try:
                        evt = await asyncio.wait_for(gdrive_queue.get(), timeout=0.2)
                        yield _sse(evt)
                    except asyncio.TimeoutError:
                        pass
                while not gdrive_queue.empty():
                    yield _sse(gdrive_queue.get_nowait())

                uploaded_file_path = await task
                is_uploaded = True
            except Exception as e:
                yield _sse({"error": f"Failed to fetch video from Google Drive: {str(e)}", "status": 400})
                return
        elif req_clean.startswith("upload_") or req_clean.startswith("/api/video/") or req_clean.startswith("file://") or os.path.exists(req_clean):
            is_uploaded = True
        elif (UPLOADS_DIR / os.path.basename(req_clean.split("?")[0])).exists():
            is_uploaded = True
        else:
            from backend.routers.media import _find_video_file_on_disk
            found_candidate = _find_video_file_on_disk(req_clean)
            if found_candidate and found_candidate.exists():
                is_uploaded = True
                uploaded_file_path = found_candidate

        if is_uploaded:
            if uploaded_file_path is None:
                from backend.routers.media import _find_video_file_on_disk
                found = _find_video_file_on_disk(req_clean)
                if found and found.exists():
                    uploaded_file_path = found
                elif os.path.exists(req_clean):
                    uploaded_file_path = Path(req_clean)
                elif (UPLOADS_DIR / os.path.basename(req_clean.split("?")[0])).exists():
                    uploaded_file_path = UPLOADS_DIR / os.path.basename(req_clean.split("?")[0])
                elif (TEMP_DIR / os.path.basename(req_clean.split("?")[0])).exists():
                    uploaded_file_path = TEMP_DIR / os.path.basename(req_clean.split("?")[0])
                else:
                    yield _sse({"error": "Uploaded video file not found on disk. Please upload again.", "status": 404})
                    return

            video_id = uploaded_file_path.stem
            canonical_url = req_clean if is_gdrive else f"/api/video/{uploaded_file_path.name}"
            video_url = f"/api/video/{uploaded_file_path.name}"
            source_type = "gdrive" if is_gdrive else "upload"

            yield _sse({
                "step": 1,
                "step_progress": 30,
                "overall_progress": 8,
                "stage": "Inspecting Video File",
                "detail": f"Reading streams & container metadata from {uploaded_file_path.name}...",
                "message": f"Inspecting video file: {uploaded_file_path.name}..."
            })

            try:
                metadata = await asyncio.to_thread(get_video_file_metadata, uploaded_file_path)
                title = metadata.get("title") or (uploaded_file_path.stem.replace("gdrive_", "GDrive: ") if is_gdrive else uploaded_file_path.stem)
                channel = "Google Drive" if is_gdrive else "Local Upload"
                duration = metadata.get("duration", 0.0)
                is_live = False
                live_status = "not_live"
                yield _sse({
                    "step": 1,
                    "step_progress": 100,
                    "overall_progress": 25,
                    "stage": "Video Verified",
                    "detail": f"Loaded video \"{title[:45]}\" ({int(duration)}s, {metadata.get('width')}x{metadata.get('height')})",
                    "message": f"Loaded video — \"{title[:45]}\" ({int(duration)}s)"
                })
            except Exception as e:
                yield _sse({"error": f"Failed to probe uploaded video metadata: {str(e)}", "status": 500})
                return

            logger.info(f"Local video loaded: title='{title}', duration={duration}s, path={uploaded_file_path}")

            # ── Step 2: Heatmap via acoustic energy ──────────────────────────
            yield _sse({
                "step": 2,
                "step_progress": 40,
                "overall_progress": 35,
                "stage": "Computing Acoustic Heatmap",
                "detail": "Analyzing audio energy envelope & speech intensity peaks...",
                "message": "Computing audio engagement curve..."
            })
            if use_signals:
                # Runs alongside the audio analysis and transcription; awaited before the AI step.
                scene_cuts_task = asyncio.create_task(asyncio.to_thread(detect_scene_cuts, uploaded_file_path))
            try:
                heatmap = await _load_audio_heatmap(uploaded_file_path, duration)
                heatmap_from_audio = True
                yield _sse({
                    "step": 2,
                    "step_progress": 100,
                    "overall_progress": 50,
                    "stage": "Acoustic Peaks Decoded",
                    "detail": f"Acoustic engagement heatmap parsed — {len(heatmap)} audience interest data points generated.",
                    "message": f"Acoustic energy heatmap loaded ({len(heatmap)} points)."
                })
            except Exception as e:
                logger.warning(f"Heatmap calculation error: {e}")
                heatmap = []
                yield _sse({
                    "step": 2,
                    "step_progress": 100,
                    "overall_progress": 50,
                    "stage": "Dialogue Fallback",
                    "detail": "Proceeding with full dialogue transcript analysis.",
                    "message": "Proceeding with speech transcription..."
                })

            # ── Step 3: Speech Recognition via Whisper AI ───────────────────
            expected_video_lang = None
            req_lang = (request.transcript_language or "").lower().strip()
            if req_lang in ("id", "in"):
                expected_video_lang = "id"
            elif req_lang == "en":
                expected_video_lang = "en"

            if request.subtitles:
                yield _sse({
                    "step": 3,
                    "step_progress": 30,
                    "overall_progress": 55,
                    "stage": "Parsing Subtitles",
                    "detail": "Parsing custom SRT/TXT subtitle timestamps...",
                    "message": "Parsing manual subtitles..."
                })
                try:
                    transcript_lines = parse_manual_subtitles(request.subtitles, duration)
                    if not transcript_lines:
                        raise Exception("Custom subtitles parsed into empty array.")
                    check_man = validate_transcript_language(transcript_lines, title=title)
                    if not check_man['is_supported']:
                        yield _sse({
                            "error": f"Bahasa subtitle tidak didukung: terdeteksi {check_man['name']}. Cheat Clip Pro hanya memproses bahasa Indonesia dan Inggris.",
                            "status": 400
                        })
                        return
                    yield _sse({
                        "step": 3,
                        "step_progress": 100,
                        "overall_progress": 70,
                        "stage": "Subtitles Ready",
                        "detail": f"Custom subtitles parsed — {len(transcript_lines)} timestamped lines loaded ({check_man['name']}).",
                        "message": f"Custom subtitles parsed — {len(transcript_lines)} lines loaded successfully ({check_man['name']})."
                    })
                except Exception as e:
                    yield _sse({"error": f"Failed to parse manual subtitles: {str(e)}", "status": 400})
                    return
            else:
                loop = asyncio.get_running_loop()
                progress_queue = asyncio.Queue()

                def whisper_progress(stage: str, detail: str, step_pct: int = 30):
                    loop.call_soon_threadsafe(progress_queue.put_nowait, {
                        "step": 3,
                        "step_progress": step_pct,
                        "overall_progress": min(68, 50 + int(step_pct * 0.2)),
                        "stage": stage,
                        "detail": detail,
                        "message": detail
                    })

                yield _sse({
                    "step": 3,
                    "step_progress": 25,
                    "overall_progress": 55,
                    "stage": "Transcribing with Whisper",
                    "detail": "Running OpenAI Whisper neural speech model on video audio track...",
                    "message": "Transcribing video dialogue with Whisper AI..."
                })

                try:
                    task = asyncio.create_task(
                        asyncio.to_thread(transcribe_local_video_file, uploaded_file_path, whisper_progress, expected_video_lang)
                    )
                    try:
                        while not task.done():
                            try:
                                evt = await asyncio.wait_for(progress_queue.get(), timeout=0.2)
                                yield _sse(evt)
                            except asyncio.TimeoutError:
                                pass

                        while not progress_queue.empty():
                            yield _sse(progress_queue.get_nowait())

                        transcript_lines = await task
                    finally:
                        if task and not task.done():
                            task.cancel()
                        elif task and not task.cancelled():
                            try:
                                task.exception()
                            except (asyncio.CancelledError, Exception):
                                pass
                    if not transcript_lines:
                        if is_mock:
                            transcript_lines = [
                                {"text": "Hello and welcome to this video.",            "start":  0.0, "duration": 3.0},
                                {"text": "Today we are looking at how this app works.",  "start":  3.0, "duration": 4.0},
                                {"text": "It finds viral hotspots and highlights them.",  "start":  7.0, "duration": 4.0},
                                {"text": "This works locally on any uploaded file.",     "start": 11.0, "duration": 3.0},
                            ]
                        else:
                            yield _sse({
                                "error": "No spoken words were detected in this video file. Ensure the video contains clear audible speech.",
                                "status": 400
                            })
                            return

                    check_up = validate_transcript_language(transcript_lines, title=title)
                    if not check_up['is_supported']:
                        yield _sse({
                            "error": (
                                f"Video ini terdeteksi menggunakan percakapan dalam bahasa {check_up['name']}. "
                                "Cheat Clip Pro difokuskan khusus untuk video dalam Bahasa Indonesia dan Bahasa Inggris saja."
                            ),
                            "status": 400
                        })
                        return

                    yield _sse({
                        "step": 3,
                        "step_progress": 100,
                        "overall_progress": 70,
                        "stage": "Dialogue Transcribed",
                        "detail": f"Whisper speech-to-text complete ({check_up['name']}) — {len(transcript_lines)} timestamped dialogue sentences ready.",
                        "message": f"Whisper transcribed {len(transcript_lines)} dialogue segments successfully ({check_up['name']})."
                    })
                except Exception as e:
                    if is_mock:
                        transcript_lines = [
                            {"text": "Sample speech from uploaded mock video.", "start": 0.0, "duration": 4.0},
                            {"text": "Highlighting viral moments automatically.", "start": 4.0, "duration": 5.0}
                        ]
                    else:
                        yield _sse({"error": f"Whisper transcription failed: {str(e)}", "status": 500})
                        return

        elif is_twitch_url(req_clean):
            # ── Twitch extraction path ──────────────────────────────────────
            source_type = "twitch"
            video_url = None
            tw_info = extract_twitch_info(req_clean)
            if not tw_info:
                yield _sse({"error": "Invalid Twitch URL. Please provide a valid Twitch VOD (e.g. https://www.twitch.tv/videos/12345678) or Clip link.", "status": 400})
                return
            
            canonical_url = get_twitch_canonical_url(tw_info)
            video_id = f"twitch_{tw_info['id']}" if tw_info["type"] == "vod" else f"twitch_clip_{tw_info['id']}"

            yield _sse({
                "step": 1,
                "step_progress": 30,
                "overall_progress": 8,
                "stage": "Connecting to Twitch",
                "detail": f"Connecting to Twitch & fetching {'VOD' if tw_info['type'] == 'vod' else 'Clip'} metadata...",
                "message": "Connecting to Twitch — fetching video title and duration..."
            })

            try:
                meta_state: dict = {}
                async for sse_chunk in _fetch_metadata_with_keepalive(
                    canonical_url,
                    request.proxy,
                    request.cookies,
                    "Connecting to Twitch",
                    f"Connecting to Twitch & fetching {'VOD' if tw_info['type'] == 'vod' else 'Clip'} metadata",
                    "Connecting to Twitch — fetching video title and duration",
                    meta_state,
                    timeout_sec=25,
                ):
                    yield sse_chunk

                if meta_state.get("timed_out"):
                    raise TimeoutError("Connecting to Twitch timed out while fetching video metadata (25s).")

                metadata = meta_state["metadata"]
                title    = metadata["title"]
                channel  = metadata.get("channel", "Twitch Streamer")
                duration = metadata["duration"]
                heatmap  = metadata.get("heatmap") or []
                is_live  = metadata.get("is_live", False)
                live_status = metadata.get("live_status", "not_live")
                
                yield _sse({
                    "step": 1,
                    "step_progress": 100,
                    "overall_progress": 25,
                    "stage": "Twitch Video Verified",
                    "detail": f"Loaded metadata for \"{title[:45]}\" ({int(duration)}s)",
                    "message": f"Connected to Twitch — \"{title[:45]}\" ({int(duration)}s)"
                })
            except Exception as e:
                msg = e.detail if isinstance(e, HTTPException) else str(e)
                yield _sse({"error": f"Failed to fetch Twitch video details: {msg}", "status": 500})
                return

            logger.info(f"Twitch metadata fetched: title='{title}', duration={duration}s, heatmap_pts={len(heatmap)}")

            # ── Step 2: Heatmap ──────────────────────────────────────────────
            yield _sse({
                "step": 2,
                "step_progress": 100,
                "overall_progress": 50,
                "stage": "Dialogue Fallback",
                "detail": "No native replay telemetry for Twitch — relying on Whisper AI dialogue & audio peak analysis.",
                "message": "No replay telemetry for Twitch — analyzing transcript content..."
            })

            # ── Step 3: Transcription (Whisper AI or Manual) ────────────────
            if request.subtitles:
                yield _sse({
                    "step": 3,
                    "step_progress": 30,
                    "overall_progress": 55,
                    "stage": "Parsing Subtitles",
                    "detail": "Parsing custom SRT/TXT subtitle timestamps...",
                    "message": "Parsing manual subtitles..."
                })
                try:
                    transcript_lines = parse_manual_subtitles(request.subtitles, duration)
                    if not transcript_lines:
                        raise Exception("Custom subtitles parsed into empty array.")
                    check_man = validate_transcript_language(transcript_lines, expected_video_lang=None, title=title)
                    if not check_man['is_supported']:
                        yield _sse({
                            "error": f"Bahasa subtitle tidak didukung: terdeteksi {check_man['name']}. Cheat Clip Pro hanya memproses bahasa Indonesia dan Inggris.",
                            "status": 400
                        })
                        return
                    yield _sse({
                        "step": 3,
                        "step_progress": 100,
                        "overall_progress": 70,
                        "stage": "Subtitles Ready",
                        "detail": f"Custom subtitles parsed — {len(transcript_lines)} timestamped lines loaded ({check_man['name']}).",
                        "message": f"Custom subtitles parsed — {len(transcript_lines)} lines loaded successfully ({check_man['name']})."
                    })
                except Exception as e:
                    yield _sse({"error": f"Failed to parse manual subtitles: {str(e)}", "status": 400})
                    return
            else:
                loop = asyncio.get_running_loop()
                whisper_audio_queue = asyncio.Queue()
                def audio_dl_progress(stage: str, detail: str, step_pct: int = 40):
                    loop.call_soon_threadsafe(whisper_audio_queue.put_nowait, {
                        "step": 3,
                        "step_progress": step_pct,
                        "overall_progress": min(62, 54 + int(step_pct * 0.12)),
                        "stage": stage,
                        "detail": detail,
                        "message": detail
                    })

                yield _sse({
                    "step": 3,
                    "step_progress": 25,
                    "overall_progress": 55,
                    "stage": "Downloading Audio Track",
                    "detail": "Downloading Twitch audio stream for Whisper speech transcription...",
                    "message": "Downloading Twitch audio stream..."
                })

                audio_path = None
                try:
                    audio_dl_task = asyncio.create_task(
                        asyncio.to_thread(download_youtube_audio_file, video_id, None, request.proxy, request.cookies, audio_dl_progress)
                    )
                    while not audio_dl_task.done():
                        try:
                            evt = await asyncio.wait_for(whisper_audio_queue.get(), timeout=0.2)
                            yield _sse(evt)
                        except asyncio.TimeoutError:
                            pass
                    while not whisper_audio_queue.empty():
                        yield _sse(whisper_audio_queue.get_nowait())

                    audio_path = await audio_dl_task
                except Exception as dl_err:
                    logger.warning(f"Twitch audio download for Whisper failed: {dl_err}")

                if not audio_path or not Path(audio_path).exists():
                    yield _sse({"error": "Failed to download Twitch audio track for transcription. Please check the URL or try again.", "status": 500})
                    return

                # Compute acoustic energy heatmap from the audio track
                try:
                    heatmap = await _load_audio_heatmap(audio_path, duration)
                    heatmap_from_audio = True
                except Exception as e:
                    logger.warning(f"Twitch acoustic heatmap error: {e}")
                    heatmap = []

                yield _sse({
                    "step": 3,
                    "step_progress": 60,
                    "overall_progress": 60,
                    "stage": "Transcribing with Whisper",
                    "detail": "Running OpenAI Whisper neural speech model on Twitch audio track...",
                    "message": "Transcribing dialogue with Whisper AI..."
                })

                whisper_trans_queue = asyncio.Queue()
                def whisper_trans_progress(stage: str, detail: str, step_pct: int = 50):
                    loop.call_soon_threadsafe(whisper_trans_queue.put_nowait, {
                        "step": 3,
                        "step_progress": step_pct,
                        "overall_progress": min(68, 58 + int(step_pct * 0.12)),
                        "stage": stage,
                        "detail": detail,
                        "message": detail
                    })

                expected_video_lang = None
                req_lang = (request.transcript_language or "").lower().strip()
                if req_lang in ("id", "in"):
                    expected_video_lang = "id"
                elif req_lang == "en":
                    expected_video_lang = "en"

                try:
                    w_task = asyncio.create_task(
                        asyncio.to_thread(transcribe_local_video_file, audio_path, whisper_trans_progress, expected_video_lang)
                    )
                    while not w_task.done():
                        try:
                            evt = await asyncio.wait_for(whisper_trans_queue.get(), timeout=0.2)
                            yield _sse(evt)
                        except asyncio.TimeoutError:
                            pass
                    while not whisper_trans_queue.empty():
                        yield _sse(whisper_trans_queue.get_nowait())

                    transcript_lines = await w_task
                except Exception as e:
                    yield _sse({"error": f"Whisper speech transcription failed: {str(e)}", "status": 500})
                    return

                if not transcript_lines:
                    yield _sse({"error": "No spoken dialogue detected in this Twitch video by Whisper AI.", "status": 400})
                    return

                yield _sse({
                    "step": 3,
                    "step_progress": 100,
                    "overall_progress": 70,
                    "stage": "Subtitles Ready",
                    "detail": f"Subtitles generated by Whisper AI — {len(transcript_lines)} dialogue sentences with timestamps ready.",
                    "message": f"Whisper AI speech transcription complete — {len(transcript_lines)} lines parsed."
                })

        else:
            # ── YouTube extraction path ──────────────────────────────────────
            source_type = "youtube"
            video_url = None
            video_id = extract_video_id(request.url)
            if not video_id:
                if not is_mock:
                    yield _sse({"error": "Invalid YouTube URL or file reference. Please check and try again.", "status": 400})
                    return
                video_id = "dQw4w9WgXcQ"

            canonical_url = f"https://www.youtube.com/watch?v={video_id}"

            yield _sse({
                "step": 1,
                "step_progress": 30,
                "overall_progress": 8,
                "stage": "Connecting to YouTube",
                "detail": "Connecting to YouTube & fetching video metadata...",
                "message": "Connecting to YouTube — fetching video title and duration..."
            })

            channel = ""
            expected_video_lang = None
            req_lang = (request.transcript_language or "").lower().strip()
            if req_lang in ("id", "in"):
                expected_video_lang = "id"
            elif req_lang == "en":
                expected_video_lang = "en"

            try:
                meta_state: dict = {}
                async for sse_chunk in _fetch_metadata_with_keepalive(
                    canonical_url,
                    request.proxy,
                    request.cookies,
                    "Connecting to YouTube",
                    "Connecting to YouTube & fetching video metadata",
                    "Connecting to YouTube — fetching video title and duration",
                    meta_state,
                    timeout_sec=25,
                ):
                    yield sse_chunk

                if meta_state.get("timed_out"):
                    logger.warning(f"fetch_video_metadata timed out after 25s for {video_id}; falling back to oEmbed title.")
                    fallback_title = None
                    try:
                        fallback_title = await asyncio.wait_for(
                            asyncio.to_thread(get_youtube_oembed_title, video_id),
                            timeout=6,
                        )
                    except Exception:
                        pass
                    metadata = {
                        "title": fallback_title or f"YouTube Video ({video_id})",
                        "channel": "",
                        "duration": 0.0,
                        "heatmap": [],
                        "is_live": False,
                        "live_status": "not_live",
                        "audio_language": "",
                    }
                else:
                    metadata = meta_state["metadata"]
                title    = metadata["title"]
                channel  = metadata.get("channel", "")
                duration = metadata["duration"]
                heatmap  = metadata.get("heatmap") or []
                is_live  = metadata.get("is_live", False)
                live_status = metadata.get("live_status", "not_live")
                
                # If transcript_language was not explicitly provided by request, infer from metadata
                if not expected_video_lang:
                    audio_lang_raw = (metadata.get("audio_language") or "").lower().strip()
                    if audio_lang_raw in ("id", "in"):
                        expected_video_lang = "id"
                    elif audio_lang_raw == "en":
                        expected_video_lang = "en"
                yield _sse({
                    "step": 1,
                    "step_progress": 100,
                    "overall_progress": 25,
                    "stage": "Video Verified",
                    "detail": f"Loaded metadata for \"{title[:45]}\" ({int(duration)}s)",
                    "message": f"Connected — \"{title[:45]}\" ({int(duration)}s)"
                })
            except Exception as e:
                if is_mock:
                    title = "Mock YouTube Video"
                    channel = "Cheat Clip Pro"
                    duration = 212.0
                    heatmap = []
                    is_live = False
                    live_status = "not_live"
                    yield _sse({
                        "step": 1,
                        "step_progress": 100,
                        "overall_progress": 25,
                        "stage": "Video Verified",
                        "detail": "Loaded mock video metadata (212s)",
                        "message": "Mock video metadata loaded"
                    })
                else:
                    msg = e.detail if isinstance(e, HTTPException) else str(e)
                    yield _sse({"error": f"Failed to fetch video details: {msg}", "status": 500})
                    return

            logger.info(f"Metadata fetched: title='{title}', duration={duration}s, heatmap_pts={len(heatmap)}")

            # ── Step 2: Heatmap ──────────────────────────────────────────────────
            yield _sse({
                "step": 2,
                "step_progress": 40,
                "overall_progress": 35,
                "stage": "Scraping Retention",
                "detail": "Extracting viewer replay telemetry and retention curve...",
                "message": "Scraping player viewer retention curve..."
            })
            if heatmap:
                yield _sse({
                    "step": 2,
                    "step_progress": 100,
                    "overall_progress": 50,
                    "stage": "Retention Decoded",
                    "detail": f"Viewer retention heatmap loaded — {len(heatmap)} audience interest data points parsed.",
                    "message": f"Viewer retention heatmap loaded — {len(heatmap)} data points scraped."
                })
            else:
                yield _sse({
                    "step": 2,
                    "step_progress": 100,
                    "overall_progress": 50,
                    "stage": "Dialogue Fallback",
                    "detail": "No heatmap curve available — relying on full transcript dialogue analysis.",
                    "message": "No heatmap available for this video — will rely on transcript content analysis."
                })

            # ── Step 3: Transcript ───────────────────────────────────────────────
            if request.subtitles:
                yield _sse({
                    "step": 3,
                    "step_progress": 30,
                    "overall_progress": 55,
                    "stage": "Parsing Subtitles",
                    "detail": "Parsing custom SRT/TXT subtitle timestamps...",
                    "message": "Parsing manual subtitles..."
                })
                try:
                    transcript_lines = parse_manual_subtitles(request.subtitles, duration)
                    if not transcript_lines:
                        raise Exception("Custom subtitles parsed into empty array.")
                    check_man = validate_transcript_language(transcript_lines, expected_video_lang=None, title=title)
                    if not check_man['is_supported']:
                        yield _sse({
                            "error": f"Bahasa subtitle tidak didukung: terdeteksi {check_man['name']}. Cheat Clip Pro hanya memproses bahasa Indonesia dan Inggris.",
                            "status": 400
                        })
                        return
                    if check_man['mismatch_detected']:
                        yield _sse({
                            "error": check_man['error_message'],
                            "status": 400
                        })
                        return

                    yield _sse({
                        "step": 3,
                        "step_progress": 100,
                        "overall_progress": 70,
                        "stage": "Subtitles Ready",
                        "detail": f"Custom subtitles parsed — {len(transcript_lines)} timestamped lines loaded ({check_man['name']}).",
                        "message": f"Custom subtitles parsed — {len(transcript_lines)} lines loaded successfully ({check_man['name']})."
                    })
                except Exception as e:
                    yield _sse({"error": f"Failed to parse manual subtitles: {str(e)}", "status": 400})
                    return
            else:
                loop = asyncio.get_running_loop()
                progress_queue = asyncio.Queue()

                def progress_callback(stage: str, detail: str, step_pct: int = 30):
                    loop.call_soon_threadsafe(progress_queue.put_nowait, {
                        "step": 3,
                        "step_progress": step_pct,
                        "overall_progress": min(68, 50 + int(step_pct * 0.2)),
                        "stage": stage,
                        "detail": detail,
                        "message": detail
                    })

                # Initial stage event
                yield _sse({
                    "step": 3,
                    "step_progress": 25,
                    "overall_progress": 55,
                    "stage": "Fetching Subtitles",
                    "detail": "Initializing multi-tier subtitle extraction pipeline...",
                    "message": "Initializing multi-tier subtitle extraction pipeline..."
                })

                try:
                    transcript_state: dict = {}
                    async for sse_chunk in _run_step3_task_with_timeout(
                        fetch_transcript,
                        (video_id, request.proxy, progress_callback, request.cookies, expected_video_lang),
                        progress_queue,
                        transcript_state,
                        timeout_sec=50.0,
                        timeout_message=f"Subtitle extraction timed out after 50s for {video_id}",
                        initial_stage="Fetching Subtitles",
                        initial_detail="Initializing multi-tier subtitle extraction pipeline...",
                        initial_step_pct=25,
                        initial_overall_pct=55,
                    ):
                        yield sse_chunk

                    if transcript_state.get("error"):
                        raise transcript_state["error"]

                    transcript_lines = transcript_state.get("result") or []
                    # Validate that fetched transcript is strictly ID or EN and matches authentic spoken audio
                    val = validate_transcript_language(transcript_lines, expected_video_lang=expected_video_lang, title=title)
                    if not val['is_supported'] or val['mismatch_detected']:
                        logger.warning(f"Fetched YouTube transcript rejected by language validator: {val.get('error_message')}. Discarding to trigger Whisper AI fallback...")
                        transcript_lines = []
                        raise Exception(f"Transcript language validation rejected: {val.get('error_message')}")

                    yield _sse({
                        "step": 3,
                        "step_progress": 100,
                        "overall_progress": 70,
                        "stage": "Subtitles Ready",
                        "detail": f"Subtitles loaded ({val['name']}) — {len(transcript_lines)} dialogue sentences with timestamps ready.",
                        "message": f"Subtitles loaded ({val['name']}) — {len(transcript_lines)} lines parsed successfully."
                    })
                except Exception as e:
                    if is_mock:
                        transcript_lines = [
                            {"text": "Hello and welcome to this video.",            "start":  0.0, "duration": 3.0},
                            {"text": "Today we are looking at how this app works.",  "start":  3.0, "duration": 4.0},
                            {"text": "It finds viral hotspots and highlights them.",  "start":  7.0, "duration": 4.0},
                            {"text": "Most people think it's magic.",               "start": 11.0, "duration": 3.0},
                            {"text": "But it uses YouTube player heatmaps.",         "start": 14.0, "duration": 4.0},
                            {"text": "And processes them with Gemini AI models.",    "start": 18.0, "duration": 4.0},
                            {"text": "This is changing how editors crop videos.",    "start": 22.0, "duration": 5.0},
                            {"text": "If you want to grow on TikTok, try it.",      "start": 27.0, "duration": 5.0},
                            {"text": "We will explore the code next.",               "start": 32.0, "duration": 3.0},
                        ]
                        yield _sse({
                            "step": 3,
                            "step_progress": 100,
                            "overall_progress": 70,
                            "stage": "Subtitles Ready",
                            "detail": "Mock mode — 9 sample dialogue lines loaded.",
                            "message": "Mock mode — using sample transcript."
                        })
                    elif is_live or live_status in ('is_live', 'is_upcoming', 'post_live'):
                        yield _sse({
                            "error": (
                                "No subtitles could be retrieved because this video is currently live, "
                                "upcoming, or recently completed (post-live processing). Subtitles are only "
                                "available once the live stream ends and YouTube finishes processing the video. "
                                "You can upload custom subtitles manually to analyze this video."
                            ),
                            "status": 400
                        })
                        return
                    else:
                        # ── Automatic Whisper AI Neural Speech Recognition Fallback ───
                        logger.info(f"Direct subtitles unavailable for {video_id}. Attempting automatic Whisper AI speech transcription fallback...")
                        yield _sse({
                            "step": 3,
                            "step_progress": 35,
                            "overall_progress": 56,
                            "stage": "AI Speech Fallback",
                            "detail": "Direct YouTube subtitles restricted (Bot check / No CC). Downloading audio track & transcribing with Whisper AI...",
                            "message": "Direct subtitles restricted — downloading audio & running Whisper AI..."
                        })

                        audio_path = None
                        try:
                            whisper_audio_queue = asyncio.Queue()
                            def audio_dl_progress(stage: str, detail: str, step_pct: int = 40):
                                loop.call_soon_threadsafe(whisper_audio_queue.put_nowait, {
                                    "step": 3,
                                    "step_progress": step_pct,
                                    "overall_progress": min(62, 54 + int(step_pct * 0.12)),
                                    "stage": stage,
                                    "detail": detail,
                                    "message": detail
                                })

                            audio_dl_state: dict = {}
                            async for sse_chunk in _run_step3_task_with_timeout(
                                download_youtube_audio_file,
                                (video_id, None, request.proxy, request.cookies, audio_dl_progress),
                                whisper_audio_queue,
                                audio_dl_state,
                                timeout_sec=120.0,
                                timeout_message=f"Audio download for Whisper timed out after 120s for {video_id}",
                                initial_stage="AI Speech Fallback",
                                initial_detail="Downloading audio track for Whisper AI...",
                                initial_step_pct=35,
                                initial_overall_pct=56,
                            ):
                                yield sse_chunk

                            if audio_dl_state.get("error"):
                                raise audio_dl_state["error"]

                            audio_path = audio_dl_state.get("result")
                        except Exception as dl_err:
                            logger.warning(f"Audio download for Whisper failed: {dl_err}")

                        if audio_path and Path(audio_path).exists():
                            yield _sse({
                                "step": 3,
                                "step_progress": 60,
                                "overall_progress": 60,
                                "stage": "Transcribing with Whisper",
                                "detail": "Running OpenAI Whisper neural speech model on video audio track...",
                                "message": "Transcribing dialogue with Whisper AI..."
                            })

                            whisper_trans_queue = asyncio.Queue()
                            def whisper_trans_progress(stage: str, detail: str, step_pct: int = 50):
                                loop.call_soon_threadsafe(whisper_trans_queue.put_nowait, {
                                    "step": 3,
                                    "step_progress": step_pct,
                                    "overall_progress": min(68, 58 + int(step_pct * 0.12)),
                                    "stage": stage,
                                    "detail": detail,
                                    "message": detail
                                })

                            try:
                                w_task = asyncio.create_task(
                                    asyncio.to_thread(transcribe_local_video_file, audio_path, whisper_trans_progress, expected_video_lang)
                                )
                                try:
                                    while not w_task.done():
                                        try:
                                            evt = await asyncio.wait_for(whisper_trans_queue.get(), timeout=0.2)
                                            yield _sse(evt)
                                        except asyncio.TimeoutError:
                                            pass
                                    while not whisper_trans_queue.empty():
                                        yield _sse(whisper_trans_queue.get_nowait())

                                    transcript_lines = await w_task
                                finally:
                                    if w_task and not w_task.done():
                                        w_task.cancel()
                                    elif w_task and not w_task.cancelled():
                                        try:
                                            w_task.exception()
                                        except (asyncio.CancelledError, Exception):
                                            pass
                            except Exception as w_err:
                                logger.warning(f"Whisper transcription failed: {w_err}")
                                transcript_lines = []

                            if transcript_lines:
                                w_check = validate_transcript_language(transcript_lines, expected_video_lang=expected_video_lang, title=title)
                                if not w_check['is_supported']:
                                    yield _sse({
                                        "error": (
                                            f"Audio video ini terdeteksi menggunakan percakapan dalam bahasa {w_check['name']}. "
                                            "Cheat Clip Pro difokuskan khusus untuk video dalam Bahasa Indonesia dan Bahasa Inggris saja."
                                        ),
                                        "status": 400
                                    })
                                    return

                                if duration <= 0.0:
                                    try:
                                        audio_meta = await asyncio.to_thread(get_video_file_metadata, audio_path)
                                        duration = float(audio_meta.get("duration") or 0.0)
                                    except Exception:
                                        pass
                                    if duration <= 0.0 and transcript_lines:
                                        last = transcript_lines[-1]
                                        duration = float(last.get("start", 0.0) + last.get("duration", 0.0))

                                if (not heatmap or len(heatmap) == 0) and duration > 0.0:
                                    try:
                                        heatmap = await _load_audio_heatmap(audio_path, duration)
                                        heatmap_from_audio = True
                                    except Exception as hm_err:
                                        logger.warning(f"Heatmap calculation from audio failed: {hm_err}")
                                elif use_signals:
                                    # Keep YouTube's retention heatmap; the loudness profile only feeds line signals.
                                    try:
                                        audio_profile = await asyncio.to_thread(read_audio_profile, audio_path)
                                    except Exception as prof_err:
                                        logger.warning(f"Audio profile from downloaded audio failed: {prof_err}")

                                yield _sse({
                                    "step": 3,
                                    "step_progress": 100,
                                    "overall_progress": 70,
                                    "stage": "Subtitles Ready",
                                    "detail": f"Whisper speech-to-text complete ({w_check['name']}) — {len(transcript_lines)} dialogue sentences with timestamps ready.",
                                    "message": f"Whisper transcribed {len(transcript_lines)} lines parsed successfully ({w_check['name']})."
                                })
                            elif heatmap and len(heatmap) > 0 and duration > 0:
                                logger.info(f"Subtitles blocked for {video_id}, but retention Heatmap is available! Generating AI clips from Heatmap retention peaks...")
                                yield _sse({
                                    "step": 3,
                                    "step_progress": 100,
                                    "overall_progress": 70,
                                    "stage": "Heatmap Fallback",
                                    "detail": "Subtitel dibatasi server. Menggunakan data Heatmap retensi penonton YouTube untuk menemukan momen terbaik...",
                                    "message": "Subtitel tidak tersedia — beralih ke analisis Heatmap tayangan ulang."
                                })
                                sorted_heatmap = sorted(heatmap, key=lambda x: x.get("value", 0.0), reverse=True)
                                transcript_lines = []
                                for idx, pt in enumerate(sorted_heatmap[:100]):
                                    pt_start = float(pt.get("start_time", 0.0))
                                    pt_end = float(pt.get("end_time", pt_start + 10.0))
                                    transcript_lines.append({
                                        "start": pt_start,
                                        "duration": max(5.0, pt_end - pt_start),
                                        "text": f"[Puncak Retensi Tayangan Ulang #{idx+1} ({int(pt.get('value', 0.0)*100)}%)]"
                                    })
                                transcript_lines.sort(key=lambda x: x["start"])
                            else:
                                msg = e.detail if isinstance(e, HTTPException) else str(e)
                                yield _sse({"error": f"Speech transcription failed: {msg}", "status": 400})
                                return
                        elif heatmap and len(heatmap) > 0 and duration > 0:
                            logger.info(f"Subtitles blocked for {video_id}, but retention Heatmap is available! Generating AI clips from Heatmap retention peaks...")
                            yield _sse({
                                "step": 3,
                                "step_progress": 100,
                                "overall_progress": 70,
                                "stage": "Heatmap Fallback",
                                "detail": "Subtitel dibatasi server. Menggunakan data Heatmap retensi penonton YouTube untuk menemukan momen terbaik...",
                                "message": "Subtitel tidak tersedia — beralih ke analisis Heatmap tayangan ulang."
                            })
                            sorted_heatmap = sorted(heatmap, key=lambda x: x.get("value", 0.0), reverse=True)
                            transcript_lines = []
                            for idx, pt in enumerate(sorted_heatmap[:100]):
                                pt_start = float(pt.get("start_time", 0.0))
                                pt_end = float(pt.get("end_time", pt_start + 10.0))
                                transcript_lines.append({
                                    "start": pt_start,
                                    "duration": max(5.0, pt_end - pt_start),
                                    "text": f"[Puncak Retensi Tayangan Ulang #{idx+1} ({int(pt.get('value', 0.0)*100)}%)]"
                                })
                            transcript_lines.sort(key=lambda x: x["start"])
                        else:
                            msg = e.detail if isinstance(e, HTTPException) else str(e)
                            yield _sse({"error": msg, "status": 400})
                            return

        # Estimate duration from transcript if missing
        if duration == 0.0 and transcript_lines:
            last = transcript_lines[-1]
            duration = last.get("start", 0.0) + last.get("duration", 0.0)

        # Slice transcript based on custom search range if provided
        start_bound = 0.0
        end_bound = duration
        if request.range_start is not None or request.range_end is not None:
            start_bound = request.range_start if request.range_start is not None else 0.0
            end_bound = request.range_end if request.range_end is not None else duration

            if start_bound < 0.0:
                start_bound = 0.0
            if end_bound > duration:
                end_bound = duration

            if start_bound >= end_bound:
                yield _sse({"error": "Invalid search range: start time must be less than end time.", "status": 400})
                return

            filtered_lines = []
            for line in transcript_lines:
                ls = line.get("start", 0.0)
                le = ls + line.get("duration", 0.0)
                if max(ls, start_bound) < min(le, end_bound):
                    filtered_lines.append(line)
            
            transcript_lines = filtered_lines
            if not transcript_lines:
                yield _sse({"error": f"No subtitles found in the specified range {start_bound}s to {end_bound}s.", "status": 400})
                return
            
            duration = end_bound - start_bound
            logger.info(f"Filtered transcript to custom range: {start_bound}s to {end_bound}s (duration: {duration}s)")

        # Enrich transcript with heatmap engagement scores
        enriched_transcript = []
        for line in transcript_lines:
            ls   = line.get("start", 0.0)
            ld   = line.get("duration", 0.0)
            le   = ls + ld
            score = get_average_heatmap_value(ls, le, heatmap)
            enriched_line = {
                "start":      round(ls, 2),
                "end":        round(le, 2),
                "text":       line.get("text", ""),
                "engagement": round(score, 3)
            }
            for key in ("words", "reactions"):
                if line.get(key):
                    enriched_line[key] = line[key]
            enriched_transcript.append(enriched_line)

        # Tag each line with what the audio/picture shows (laughter, loud peaks, new shots).
        scene_cuts: List[float] = []
        if scene_cuts_task is not None:
            wait_start = asyncio.get_event_loop().time()
            while not scene_cuts_task.done():
                done, _ = await asyncio.wait([scene_cuts_task], timeout=1.5)
                if done:
                    break
                waited = int(asyncio.get_event_loop().time() - wait_start)
                if waited >= 45:
                    logger.warning("Scene cut detection still running after 45s; continuing without it.")
                    break
                yield _sse({
                    "step": 4,
                    "keepalive": True,
                    "step_progress": 5,
                    "overall_progress": 71,
                    "stage": "Scene Detection",
                    "detail": f"Finding shot changes in the video ({waited}s)...",
                    "message": f"Finding shot changes in the video ({waited}s)...",
                })
            if scene_cuts_task.done() and not scene_cuts_task.cancelled():
                scene_cuts = scene_cuts_task.result() or []
        signal_summary = annotate_transcript(
            enriched_transcript,
            profile=audio_profile,
            cuts=scene_cuts,
            set_engagement=heatmap_from_audio and bool(audio_profile),
        ) if use_signals else {"has_any": False}
        if use_signals:
            logger.info(
                f"Scene signals: audio={signal_summary['has_audio']} reactions={signal_summary['has_reactions']} "
                f"cuts={len(scene_cuts)} tagged_lines={signal_summary['tagged_lines']}/{len(enriched_transcript)}"
            )

        # ── Mock short-circuit ───────────────────────────────────────────────
        if is_mock:
            mock_stages = [
                ("Context Assembly", "Aligning 9 transcript dialogue lines with retention telemetry...", 30, 78),
                ("Viral Hook & Curiosity Detection", "Scanning transcript dialogue for viral hooks & curiosity gaps...", 65, 88),
                ("Virality Scoring & Selection", "Calculating virality coefficients and formatting clip candidates...", 92, 95),
            ]
            for s_name, s_detail, s_prog, o_prog in mock_stages:
                yield _sse({
                    "step": 4,
                    "step_progress": s_prog,
                    "overall_progress": o_prog,
                    "stage": s_name,
                    "detail": s_detail,
                    "model": "gemini-2.5-flash (Mock)",
                    "message": f"Mock AI ({s_name}): {s_detail}"
                })
                await asyncio.sleep(0.7)

            mock_clips = [
                ViralClip(title="Finding hotspots using heatmaps",  start_time=11.0, end_time=22.0, hook_time=14.0, virality_score=95,
                          key_quotes=["Uses YouTube player heatmaps.", "Processes using Gemini AI."],
                          transcript="Most people think it's magic. But it uses YouTube player heatmaps.",
                          title_suggestion="Unlock Video Virality Secrets",
                          caption_suggestion="Stop guessing what works! Here's how to use heatmaps to find viral hotspots in seconds. 🔥",
                          hashtag_suggestion="#viralclips #videoediting #heatmaps #aitools"),
                ViralClip(title="Grow on TikTok or Reels",          start_time=22.0, end_time=32.0, hook_time=27.0, virality_score=88,
                          key_quotes=["Changing how editors crop videos.", "If you want to grow on TikTok, try it."],
                          transcript="This is changing how editors crop videos. If you want to grow on TikTok, try it.",
                          title_suggestion="The Ultimate TikTok Growth Hack",
                          caption_suggestion="Want to scale your TikTok views? This tool will revolutionize your workflow. 🚀",
                          hashtag_suggestion="#tiktokgrowth #reels #shorts #editingtips"),
                ViralClip(title="Introductory overview of the tool", start_time=0.0,  end_time=11.0, hook_time=3.0, virality_score=72,
                          key_quotes=["Hello and welcome.", "Finds viral hotspots."],
                          transcript="Hello and welcome. It finds viral hotspots and highlights them.",
                          title_suggestion="Meet Cheat Clip Pro AI",
                          caption_suggestion="Say hello to your new AI co-editor. Find the absolute best parts of any video instantly.",
                          hashtag_suggestion="#cheatclippro #aiediting #growthmindset"),
            ]
            mock_heatmap = [
                HeatmapPoint(start_time=i*10.0, end_time=(i+1)*10.0,
                             value=0.2 + (0.6 if i in [2,5,8,12,16] else 0.1))
                for i in range(20)
            ] if not heatmap else [
                HeatmapPoint(start_time=float(pt.get('start_time',0.0)),
                             end_time=float(pt.get('end_time',0.0)),
                             value=float(pt.get('value',0.0)))
                for pt in heatmap
            ]
            result = AnalyzeResponse(
                video_id=video_id, title=title, channel=channel, duration=duration or 200.0,
                heatmap=mock_heatmap,
                summary="Mock analysis: this video explains how CHEAT CLIP PRO works. #aitools #videoediting #productivity",
                clips=mock_clips,
                model="Mock Gemini"
            )
            yield _sse({
                "step": 4,
                "step_progress": 100,
                "overall_progress": 100,
                "stage": "Analysis Complete",
                "detail": "Generated 3 viral clip candidates successfully.",
                "done": True,
                "result": result.model_dump()
            })
            return

        is_long_video = duration > 3600

        # ── Step 4: Detect Language, Duration Targets & Transcript Compaction ───
        detected_lang = detect_transcript_language(enriched_transcript, title)
        if not detected_lang.get('is_supported', True):
            yield _sse({
                "error": (
                    f"Transkrip video terdeteksi dalam bahasa {detected_lang.get('name')}. "
                    "Cheat Clip Pro difokuskan khusus untuk video dalam Bahasa Indonesia dan Bahasa Inggris saja."
                ),
                "status": 400
            })
            return

        lang_code = detected_lang.get('code', 'en')
        if lang_code not in ('id', 'en'):
            yield _sse({
                "error": f"Bahasa transkrip ({lang_code}) tidak valid. Cheat Clip Pro hanya memproses bahasa Indonesia dan Inggris.",
                "status": 400
            })
            return

        lang_name = detected_lang.get('name', 'English')
        logger.info(f"Detected video language: {lang_name} ({lang_code}) - confidence {detected_lang.get('confidence', 0.0)}")

        is_auto_duration = str(request.duration).lower() == "auto"
        if is_auto_duration:
            dur_range = "Auto dynamic length (~20s to ~90s max)"
            min_target_duration = 18.0
            max_target_duration = 90.0
            duration_instruction = (
                "DYNAMIC AUTO CLIP DURATION GUIDELINES:\n"
                "- STRICT MINIMUM DURATION: Every clip MUST be at least 18-20 seconds long. NEVER create micro-clips of 2, 3, 5, or 8 seconds! A 3-second clip is completely useless as a standalone Short/Reel/TikTok.\n"
                "- Intelligently adjust the duration of each individual clip based on its natural narrative flow and context so that the setup, premise, context, punchline, and resolution are fully included.\n"
                "- Generate variant clip durations naturally: ranging flexibly from approximately 20 seconds up to around 90 seconds (1 minute 30 seconds maximum). Do NOT force all clips to be the exact same length (some can be ~25-35s, some ~45-60s, and deeper discussions or stories up to around 90s).\n"
                "- Strict maximum constraint: No clip should ever exceed 90 seconds (1 minute 30 seconds). Always ensure clips begin and end cleanly at complete sentence boundaries without mid-word or mid-sentence cuts."
            )
        else:
            duration_presets = {
                "15s": {"target": "14-22s", "min": 12.0, "max": 25.0},
                "30s": {"target": "25-42s", "min": 20.0, "max": 48.0},
                "60s": {"target": "48-75s", "min": 40.0, "max": 85.0}
            }
            preset_info = duration_presets.get(str(request.duration), {"target": "25-42s", "min": 20.0, "max": 48.0})
            dur_range = preset_info["target"]
            min_target_duration = preset_info["min"]
            max_target_duration = preset_info["max"]
            duration_instruction = (
                f"STRICT CLIP DURATION REQUIREMENTS (Target: {preset_info['target']}):\n"
                f"- ABSOLUTE MINIMUM DURATION: No clip may be shorter than {int(min_target_duration)} seconds! NEVER return tiny snippets or 3-second soundbites.\n"
                f"- Include sufficient context: Ensure every clip contains the full setup, premise, conversation/gameplay context, and conclusion so it functions as a complete, engaging standalone video.\n"
                f"- Target duration range: {preset_info['target']}. Keep the clip length strictly around this window."
            )

        compile_mode = bool(getattr(request, "compile_mode", False))
        if compile_mode:
            # Compilation: many short on-theme moments, stitched into one video at render time.
            theme = (request.custom_prompt or "").strip() or "the funniest, most surprising, or most intense moments"
            dur_range = "2-14s snippets"
            min_target_duration = 2.0
            max_target_duration = 14.0
            duration_instruction = (
                "COMPILATION MODE (short snippets for one stitched compilation video):\n"
                f"- Theme: \"{theme}\". Collect EVERY short moment that clearly matches this theme.\n"
                "- Each snippet is 2 to 14 seconds: one line or a short exchange that makes sense on its own.\n"
                "- Each snippet starts and ends on complete thoughts and never overlaps another snippet.\n"
                "- Skip moments that only loosely relate to the theme. Fewer, sharper snippets beat filler."
            )

        target_info = compute_clip_targets(
            duration=duration,
            target_clip_count=request.target_clip_count,
            min_target_duration=min_target_duration,
            max_target_duration=max_target_duration,
        )
        is_auto_clip_count = target_info["is_auto"]
        target_count_num = target_info["effective_target"]
        min_clips = target_info["min_clips"]
        max_clips = target_info["max_clips"]
        clip_range = target_info["clip_range_label"]
        feasibility_note = target_info["feasibility_note"]

        # Compact fragmented subtitle lines into coherent, natural sentences without truncating the video tail
        compact_max_chunk = 15.0 if len(enriched_transcript) > 2500 else 12.0
        compact_max_words = 45 if len(enriched_transcript) > 2500 else 35
        transcript_dump = compact_transcript_for_ai(
            enriched_transcript,
            has_heatmap=bool(heatmap),
            max_chunk_duration=compact_max_chunk,
            max_words=compact_max_words,
            max_lines=10000
        )
        if not transcript_dump:
            for line in enriched_transcript:
                eng = f"|{line['engagement']:.2f}" if heatmap and line['engagement'] > 0 else ""
                transcript_dump.append(f"{line['start']:.1f}|{line['end']:.1f}{eng} {line['text']}")

        heatmap_note = (
            "Columns: start|end|audience_interest(0-1). Prioritise high-interest peaks."
            if heatmap else
            "No audience interest data. Use content hooks, energy, and story arcs."
        )
        focus_instruction = ""
        if request.custom_prompt and request.custom_prompt.strip():
            focus_instruction = (
                f"CRITICAL USER SEARCH FOCUS:\n"
                f"The user specifically wants you to find clips matching the following query/theme: \"{request.custom_prompt.strip()}\".\n"
                f"Prioritize and tailor your selection of viral clips to fit this request, while still ensuring they make good standalone clips.\n"
                f"IMPORTANT: Regardless of the language this query was typed in, your generated titles, summaries, quotes, and captions MUST REMAIN IN THE VIDEO'S SPOKEN LANGUAGE ({lang_name}). DO NOT translate the video's content to match the language of the search query.\n\n"
            )

        channel_context = f"- Channel / Host / Creator: {channel}\n" if channel else ""

        # Every prompt shows transcript lines with a global number (#N) so the AI can
        # answer with line numbers instead of inventing timestamps.
        prompt_lines = parse_compacted_lines(transcript_dump)
        line_number_of: dict = {}
        for line_no, line_str in enumerate(transcript_dump):
            line_number_of.setdefault(line_str, line_no)
        boundary_grace = min(8.0, max_target_duration * 0.15)

        line_feats = features_for_lines(prompt_lines, enriched_transcript) if signal_summary.get("has_any") else []
        line_tags = [f["tags"] for f in line_feats]
        signal_note = f"- Moment tags: {TAG_LEGEND}\n" if any(line_tags) else ""

        def _guard_clips(clips: list) -> list:
            guarded = apply_boundary_guards(
                clips or [],
                prompt_lines,
                min_duration=min_target_duration,
                max_duration=max_target_duration + boundary_grace,
                start_bound=start_bound,
                end_bound=end_bound,
            )
            return apply_signal_scores(guarded, line_feats, prompt_lines, signal_summary)

        def _prompt_line(line_str: str) -> str:
            line_no = line_number_of.get(line_str, -1)
            tags = line_tags[line_no] if 0 <= line_no < len(line_tags) else ""
            return format_prompt_line(line_no, line_str, tags)

        def _build_analysis_prompt(
            segment_lines: List[str],
            seg_start: float,
            seg_end: float,
            seg_target_count: int,
            seg_min_count: int,
            seg_max_count: int,
            is_continuation: bool = False,
            excluded_ranges: Optional[List[str]] = None,
        ) -> str:
            seg_text = "\n".join(_prompt_line(line_str) for line_str in segment_lines)
            if is_auto_clip_count and not is_continuation:
                count_block = (
                    f"DYNAMIC AUTO CLIP COUNT & TOPIC CURATION RULES:\n"
                    f"- Extract approximately {seg_min_count}-{seg_max_count} (target ~{seg_target_count}) high-impact, standalone viral clips from this segment.\n"
                    f"- High-Interest Standalone Topics Required: Every single clip MUST focus on an interesting, distinct, and compelling topic, idea, debate, story, funny moment, or revelation. Do NOT produce repetitive, weak, or trivial filler clips."
                )
                bottom_count_rule = f"Extract {seg_min_count}-{seg_max_count} distinct non-overlapping clips distributed across the transcript."
            else:
                count_block = (
                    f"MANDATORY TARGET CLIP COUNT:\n"
                    f"- You MUST extract {seg_target_count} non-overlapping clips (minimum {seg_min_count}, maximum {seg_max_count}) from this transcript segment.\n"
                    f"- Distribute your selections across the ENTIRE provided time range ({int(seg_start)}s to {int(seg_end)}s), NOT just the beginning.\n"
                    f"- Do NOT stop early after 3-5 clips; continue scanning until you reach {seg_target_count} distinct clips."
                )
                bottom_count_rule = f"MANDATORY: Return {seg_target_count} (at least {seg_min_count}) non-overlapping clips covering the full {int(seg_start)}s-{int(seg_end)}s range."

            exclusion_block = ""
            if is_continuation and excluded_ranges:
                exclusion_block = (
                    f"\nCONTINUATION PASS — AVOID ALREADY-SELECTED TIME RANGES:\n"
                    f"Only select NEW clips outside these already-extracted ranges: {', '.join(excluded_ranges[:40])}\n"
                )

            return (
                f"You are an expert viral video clip editor finding top clip candidates for TikTok, Instagram Reels, and YouTube Shorts.\n"
                f"Analyze this video transcript segment ({int(seg_start)}s to {int(seg_end)}s) and extract {seg_target_count} high-performing, standalone clip candidates.\n\n"
                f"VIDEO CONTEXT:\n"
                f"- Video Title: {title}\n"
                f"{channel_context}"
                f"- Segment Range: {int(seg_start)}s to {int(seg_end)}s (Full video: {int(duration)}s) | Target clip length: {dur_range}\n"
                f"- Heatmap: {heatmap_note}\n"
                f"{signal_note}"
                f"- DETECTED VIDEO SPOKEN LANGUAGE: {lang_name} (Code: '{lang_code}')\n\n"
                f"================================================================================\n"
                f"CRITICAL MANDATORY LANGUAGE RULE (ZERO TRANSLATION):\n"
                f"================================================================================\n"
                f"THE MAIN SPOKEN LANGUAGE OF THIS VIDEO IS: {lang_name.upper()} (Language Code: '{lang_code}').\n"
                f"YOU MUST GENERATE 100% OF ALL CONTENT STRICTLY AND EXCLUSIVELY IN {lang_name.upper()}.\n\n"
                f"1. NEVER TRANSLATE TO ANY OTHER LANGUAGE!\n"
                f"   - If the video is in English -> ALL titles, title suggestions, summaries, captions, hashtags, and quotes MUST BE 100% IN ENGLISH. Do NOT write Indonesian, Spanish, or any other language!\n"
                f"   - If the video is in Indonesian -> ALL titles, title suggestions, summaries, captions, hashtags, and quotes MUST BE 100% IN INDONESIAN. Do NOT write English, Arabic, or any other language!\n"
                f"   - CRITICAL GUARD FOR INDONESIAN VIDEOS: If speakers use occasional Arabic loanwords or Islamic greetings/phrases (e.g., 'Assalamu\'alaikum', 'Bismillah', 'Alhamdulillah', 'Insya Allah', or Arabic quotes), DO NOT TRANSLATE INTO ARABIC! The video language is 100% BAHASA INDONESIA. All titles, suggestions, and captions MUST be written strictly in BAHASA INDONESIA.\n"
                f"   - If the video is in another language -> ALL output MUST strictly match that language.\n"
                f"   - Even if the user's prompt or search query was written in another language, your output MUST REMAIN 100% IN {lang_name.upper()}.\n"
                f"2. Strict field requirements in {lang_name.upper()}:\n"
                f"   - `summary`: In {lang_name.upper()}.\n"
                f"   - `title`: Catchy title in {lang_name.upper()}, max 8 words.\n"
                f"   - `title_suggestion`: Alternative title in {lang_name.upper()}.\n"
                f"   - `caption_suggestion`: Engaging social caption in {lang_name.upper()}.\n"
                f"   - `hashtag_suggestion`: Relevant hashtags in {lang_name.upper()}.\n"
                f"   - `key_quotes`: MUST be verbatim spoken quotes directly from the transcript in {lang_name.upper()}.\n"
                f"================================================================================\n\n"
                f"{duration_instruction}\n\n"
                f"{count_block}\n"
                f"{exclusion_block}\n"
                f"{focus_instruction}"
                f"CRITICAL TITLE & ATTRIBUTION RULES (NO FIRST-PERSON 'I' OR 'ME'):\n"
                f"1. NEVER write clip titles or title suggestions using first-person pronouns ('I', 'me', 'my', 'mine', 'myself', or equivalents in other languages such as 'saya', 'aku', 'gue')!\n"
                f"2. The user posting or curating these clips is a third-party editor, NOT the person speaking in the video. Titles must NEVER make it look like the clip is expressing the user's personal opinion, story, or reaction (e.g. NEVER write 'Why I think this is bad', 'How I made $100K', 'My biggest mistake', or 'I was shocked' / in Indonesian: NEVER 'Kenapa saya...', 'Cara aku...', 'Opini gue...').\n"
                f"3. ALWAYS attribute statements to the context of the video and the actual person speaking:\n"
                f"   - Use the actual name of the speaker, host, or guest from the video title, channel name ({channel or 'Host'}), or transcript dialogue (e.g. '{channel or 'Speaker'} Explains...', 'Why {channel or 'Host'} Shocked Fans', '[Name] Reveals The Truth' / in Indonesian: '{channel or 'Host'} Menjelaskan...', 'Alasan {channel or 'Host'} Mengungkapkan...').\n"
                f"   - If the speaker's name is not explicitly stated, use their role or descriptive title (e.g. 'Host Reacts...', 'CEO Reveals...', 'Expert Explains...', 'Guest Breaks Down...' / in Indonesian: 'Host Menjelaskan...', 'Pakar Membongkar...').\n"
                f"   - Or use objective, curiosity-driven framing (e.g. 'The Real Truth About...', 'How To Master...', 'Why Most People Fail At...', 'The Harsh Reality of...' / in Indonesian: 'Fakta Sebenarnya Tentang...', 'Cara Menguasai...').\n"
                f"4. Keep titles snappy, viral, engaging, and under 8 words.\n\n"
                f"CLIP BOUNDARY & QUALITY RULES:\n"
                f"1. Every transcript line starts with its line number (#N). Choose each clip by line numbers: `start_line` is the line where the hook opens, `end_line` is the line where the payoff finishes. Then copy `start_time` from the start of line `start_line` and `end_time` from the end of line `end_line`. Never invent a time that is not in the transcript.\n"
                f"2. OPENING: start on a strong hook, a provocative question, a tension beat, or a clear story setup. Never start mid-thought, on a connector ('tapi', 'karena', 'jadi', 'terus', 'but', 'because', 'so'), or with a reference that needs earlier context ('seperti tadi', 'as I said').\n"
                f"3. ENDING: end only after the final explanation, answer, reaction, or punchline has finished. Never end on a question that is answered in the next lines, on a short filler line ('Oke.', 'Jadi gini.', 'So.'), or right before a 'tapi/karena/makanya/but/because' continuation.\n"
                f"4. NO BORING INTROS: never pick channel greetings or intros in the first 0:45 ('welcome back', 'halo semuanya', 'hari ini kita bahas', subscribe reminders) unless an explosive hook happens right there.\n"
                f"5. Judge each clip honestly: set `standalone` to false if a stranger needs earlier parts of the video to follow it, and `story_complete` to false if it stops before the payoff. Fill `hook_opening` (why the first 3 seconds hook) and `payoff_closing` (how it lands).\n\n"
                f"Transcript (#line start|end[|interest] {'[tags] ' if signal_note else ''}text):\n---\n{seg_text}\n---\n\n"
                f"Rules: pick clips by line number (#N) and copy their exact seconds; clips must start/end at sentence boundaries; do not overlap. "
                f"{bottom_count_rule} "
                f"Return clips sorted by virality_score desc."
            )

        if api_provider == "openai_compatible":
            requested_model = custom_model
        elif api_provider == "openrouter":
            requested_model = (request.openrouter_model or request.model or 'google/gemini-2.5-flash').strip()
        else:
            requested_model = (request.model or 'gemini-2.0-flash').strip()
            if any(dep in requested_model.lower() for dep in ['gemini-1.0', 'gemini-pro-vision']):
                logger.info(f"Requested model '{requested_model}' is outdated or invalid. Upgrading to gemini-2.0-flash.")
                requested_model = 'gemini-2.0-flash'

        yield _sse({
            "step": 4,
            "step_progress": 10,
            "overall_progress": 72,
            "stage": "Language & Context Assembly",
            "detail": (
                f"Source language: {lang_name} ({lang_code}). Aligning {len(transcript_dump)} dialogue segments "
                f"(target: {target_count_num} clips) for {requested_model}..."
            ),
            "model": requested_model,
            "message": f"Verified language: {lang_name}. Target {target_count_num} clips for {requested_model}."
        })

        # ── Step 4: Windowed AI Model API calls (Gemini or OpenRouter) + Continuation + Gap-Fill ───
        windows = split_transcript_into_windows(
            transcript_dump,
            start_bound=start_bound,
            end_bound=end_bound,
            desired_count=target_count_num,
            max_clips_per_call=8,
            max_lines_per_call=450,
        )
        if not windows:
            windows = [{
                "window_index": 0,
                "total_windows": 1,
                "lines": transcript_dump,
                "start_time": start_bound,
                "end_time": end_bound,
                "target_clips": target_count_num,
            }]

        gemini_client = None
        cached_gemini_models_chain = None
        if api_provider not in ("openrouter", "openai_compatible"):
            gemini_client = genai.Client(api_key=gemini_key, http_options=types.HttpOptions(timeout=120000))
            discovered_flash = await asyncio.to_thread(get_flash_models_for_key, gemini_client)
            models_to_try = [requested_model]
            for fm in discovered_flash:
                if fm not in models_to_try:
                    models_to_try.append(fm)
            for km in KNOWN_FLASH_MODELS:
                if km not in models_to_try:
                    models_to_try.append(km)
            cached_gemini_models_chain = models_to_try[:4]
            logger.info(f"Flash fallback chain prepared: {cached_gemini_models_chain}")

        async def _execute_ai_prompt(
            prompt_str: str,
            pass_label: str,
            line_count: int,
            out_state: dict,
        ):
            out_state["data"] = None
            out_state["model"] = None
            out_state["error"] = None
            out_state["quota_error"] = None

            if api_provider == "openrouter":
                req_open_model = (request.openrouter_model or request.model or "google/gemini-2.5-flash").strip()
                or_models = get_openrouter_fallback_chain(req_open_model)
                for idx, model_name in enumerate(or_models):
                    next_model_hint = or_models[idx + 1] if idx + 1 < len(or_models) else None
                    MODEL_TIMEOUT_SEC = 120.0

                    yield _sse({
                        "step": 4,
                        "step_progress": 18,
                        "overall_progress": 74,
                        "stage": f"OpenRouter Neural Dispatch ({pass_label})",
                        "detail": f"Dispatched {line_count} lines ({pass_label}) to {model_name} via OpenRouter...",
                        "model": model_name,
                        "message": f"Calling OpenRouter {model_name} ({pass_label})..."
                    })

                    task = asyncio.create_task(analyze_with_openrouter(
                        api_key=openrouter_key,
                        model_name=model_name,
                        prompt=prompt_str,
                        timeout=MODEL_TIMEOUT_SEC,
                        max_tokens=16384,
                    ))

                    call_start = asyncio.get_event_loop().time()
                    timed_out = False
                    while not task.done():
                        done, _ = await asyncio.wait([task], timeout=1.5)
                        if not done:
                            elapsed = int(asyncio.get_event_loop().time() - call_start)
                            if elapsed >= MODEL_TIMEOUT_SEC:
                                logger.warning(f"OpenRouter {model_name} exceeded {MODEL_TIMEOUT_SEC}s timeout.")
                                task.cancel()
                                timed_out = True
                                out_state["error"] = TimeoutError(f"{model_name} inference timed out after {MODEL_TIMEOUT_SEC}s")
                                break

                            step_prog = min(96, 20 + int(elapsed * 1.5))
                            overall_prog = 70 + int(step_prog * 0.28)
                            yield _sse({
                                "step": 4,
                                "keepalive": True,
                                "step_progress": step_prog,
                                "overall_progress": overall_prog,
                                "stage": f"AI Retention & Virality Synthesis ({pass_label})",
                                "detail": f"Analyzing {pass_label} using OpenRouter {model_name} ({elapsed}s)...",
                                "model": model_name,
                                "elapsed": elapsed,
                                "message": f"[{model_name} | {elapsed}s] Analyzing {pass_label}..."
                            })

                    if timed_out:
                        if next_model_hint:
                            yield _sse({
                                "step": 4,
                                "step_progress": 35,
                                "overall_progress": 76,
                                "stage": "OpenRouter Model Fallback",
                                "detail": f"{model_name} timed out — switching to {next_model_hint}...",
                                "model": next_model_hint,
                                "message": f"Switching to OpenRouter fallback model {next_model_hint}..."
                            })
                        continue

                    try:
                        validated_res = await task
                        out_state["data"] = validated_res.model_dump()
                        out_state["model"] = model_name
                        return
                    except Exception as e:
                        out_state["error"] = e
                        logger.warning(f"Error from OpenRouter {model_name} ({pass_label}): {e}")
                        err_str = str(e).lower()
                        if any(x in err_str for x in ('429', 'quota', 'credit', 'rate limit', 'balance')):
                            out_state["quota_error"] = e
                        if next_model_hint:
                            yield _sse({
                                "step": 4,
                                "step_progress": 35,
                                "overall_progress": 76,
                                "stage": "OpenRouter Model Fallback",
                                "detail": f"{model_name} issue — switching to {next_model_hint}...",
                                "model": next_model_hint,
                                "message": f"Switching to OpenRouter fallback model {next_model_hint}..."
                            })
                return
            if api_provider == "openai_compatible":
                MAX_RETRIES = 2
                MODEL_TIMEOUT_SEC = 120.0

                for attempt in range(MAX_RETRIES):
                    if attempt > 0:
                        wait = 2
                        yield _sse({
                            "step": 4,
                            "step_progress": 25,
                            "overall_progress": 75,
                            "stage": "Transient Retry",
                            "detail": f"{custom_model} busy ({pass_label}) — waiting {wait}s before retry ({attempt + 1}/{MAX_RETRIES})...",
                            "model": custom_model,
                            "message": f"{custom_model} is busy or timed out — waiting {wait}s before retry {attempt + 1}/{MAX_RETRIES}..."
                        })
                        await asyncio.sleep(wait)

                    yield _sse({
                        "step": 4,
                        "step_progress": 18,
                        "overall_progress": 74,
                        "stage": f"Custom Endpoint Dispatch ({pass_label})",
                        "detail": f"Dispatched {line_count} lines ({pass_label}) to {custom_model} via {custom_base_url}...",
                        "model": custom_model,
                        "message": f"Calling OpenAI-compatible model {custom_model} ({pass_label})..."
                    })

                    task = asyncio.create_task(analyze_with_openai_compatible(
                        api_key=custom_api_key,
                        base_url=custom_base_url,
                        model_name=custom_model,
                        prompt=prompt_str,
                        timeout=MODEL_TIMEOUT_SEC
                    ))

                    call_start = asyncio.get_event_loop().time()
                    timed_out = False
                    while not task.done():
                        done, _ = await asyncio.wait([task], timeout=1.5)
                        if not done:
                            elapsed = int(asyncio.get_event_loop().time() - call_start)
                            if elapsed >= MODEL_TIMEOUT_SEC:
                                logger.warning(f"Custom endpoint {custom_model} exceeded {MODEL_TIMEOUT_SEC}s timeout ({pass_label}).")
                                task.cancel()
                                await asyncio.gather(task, return_exceptions=True)
                                timed_out = True
                                out_state["error"] = TimeoutError(f"{custom_model} inference timed out after {MODEL_TIMEOUT_SEC}s")
                                break

                            step_prog = min(96, 20 + int(elapsed * 1.5))
                            overall_prog = 70 + int(step_prog * 0.28)
                            yield _sse({
                                "step": 4,
                                "keepalive": True,
                                "step_progress": step_prog,
                                "overall_progress": overall_prog,
                                "stage": f"AI Retention & Virality Synthesis ({pass_label})",
                                "detail": f"Analyzing {pass_label} using {custom_model} at {custom_base_url} ({elapsed}s)...",
                                "model": custom_model,
                                "elapsed": elapsed,
                                "message": f"[{custom_model} | {elapsed}s] Analyzing {pass_label}..."
                            })

                    if timed_out:
                        continue

                    try:
                        validated_res = await task
                        out_state["data"] = validated_res.model_dump()
                        out_state["model"] = custom_model
                        logger.info(f"OpenAI-compatible analysis succeeded ({pass_label}) using {custom_model} at {mask_sensitive_text(custom_base_url)}.")
                        return
                    except Exception as e:
                        out_state["error"] = e
                        logger.warning(f"Error from OpenAI-compatible endpoint {custom_model} ({pass_label}): {mask_sensitive_text(str(e))}")
                        err_str = str(e).lower()
                        if any(x in err_str for x in ('429', 'quota', 'credit', 'rate limit', 'balance')):
                            out_state["quota_error"] = e
                        if any(x in err_str for x in ('400', '401', '403', '404', 'invalid', 'unsupported', 'not found')):
                            break
                return

            full_chain = cached_gemini_models_chain or ['gemini-2.0-flash']
            # Skip models whose quota ran out recently (in this or an earlier analysis).
            models_chain = gemini_quota.available(full_chain)
            if not models_chain:
                out_state["quota_error"] = RuntimeError(
                    "429 RESOURCE_EXHAUSTED: every Gemini model in the fallback chain is out of quota; try again later."
                )
                out_state["error"] = out_state["quota_error"]
                return
            auth_failed = False
            for idx, model_name in enumerate(models_chain):
                if auth_failed:
                    break
                next_model_hint = models_chain[idx + 1] if idx + 1 < len(models_chain) else None
                MAX_RETRIES = 2
                MODEL_TIMEOUT_SEC = 120.0

                for attempt in range(MAX_RETRIES):
                    if attempt > 0:
                        wait = 2
                        yield _sse({
                            "step": 4,
                            "step_progress": 25,
                            "overall_progress": 75,
                            "stage": "Transient Retry",
                            "detail": f"{model_name} busy ({pass_label}) — waiting {wait}s before retry ({attempt + 1}/{MAX_RETRIES})...",
                            "model": model_name,
                            "message": f"{model_name} busy — waiting {wait}s before retry {attempt + 1}/{MAX_RETRIES}..."
                        })
                        await asyncio.sleep(wait)

                    yield _sse({
                        "step": 4,
                        "step_progress": 18,
                        "overall_progress": 74,
                        "stage": f"Neural Model Dispatch ({pass_label})",
                        "detail": f"Dispatched {line_count} lines ({pass_label}) to {model_name}...",
                        "model": model_name,
                        "message": f"Calling {model_name} ({pass_label}, attempt {attempt + 1}/{MAX_RETRIES})..."
                    })

                    max_out_tokens = 16384 if ("2.5" in model_name or "pro" in model_name) else 8192
                    gen_config_kwargs = {
                        "response_mime_type": "application/json",
                        "response_schema": VideoAnalysis,
                        "temperature": 0.2,
                        "max_output_tokens": max_out_tokens,
                    }
                    if "2.5" in model_name or "thinking" in model_name:
                        gen_config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)

                    task = asyncio.create_task(asyncio.to_thread(
                        gemini_client.models.generate_content,
                        model=model_name,
                        contents=prompt_str,
                        config=types.GenerateContentConfig(**gen_config_kwargs)
                    ))

                    call_start = asyncio.get_event_loop().time()
                    timed_out = False
                    while not task.done():
                        done, _ = await asyncio.wait([task], timeout=1.5)
                        if not done:
                            elapsed = int(asyncio.get_event_loop().time() - call_start)
                            if elapsed >= MODEL_TIMEOUT_SEC:
                                logger.warning(f"Model {model_name} exceeded {MODEL_TIMEOUT_SEC}s timeout ({pass_label}).")
                                task.cancel()
                                timed_out = True
                                out_state["error"] = TimeoutError(f"{model_name} inference timed out after {MODEL_TIMEOUT_SEC}s")
                                break

                            step_prog = min(94, 20 + int(elapsed * 1.1))
                            overall_prog = 70 + int(step_prog * 0.26)
                            yield _sse({
                                "step": 4,
                                "keepalive": True,
                                "step_progress": step_prog,
                                "overall_progress": overall_prog,
                                "stage": f"Viral Hook & Virality Analysis ({pass_label})",
                                "detail": f"Analyzing {pass_label} with {model_name} ({elapsed}s)...",
                                "model": model_name,
                                "elapsed": elapsed,
                                "message": f"[{model_name} | {elapsed}s] {pass_label}..."
                            })

                    if timed_out:
                        break

                    try:
                        resp_candidate = await task
                        out_state["error"] = None
                        parsed_data = None
                        if hasattr(resp_candidate, 'parsed') and resp_candidate.parsed is not None:
                            parsed = resp_candidate.parsed
                            raw_clips = getattr(parsed, 'clips', []) or []
                            if raw_clips:
                                parsed_data = {
                                    "summary": getattr(parsed, 'summary', ''),
                                    "clips": [
                                        {
                                            **_clip_quality_fields(lambda k, d=None, _c=c: getattr(_c, k, d)),
                                            "title": sanitize_first_person_title(getattr(c, 'title', ''), channel, lang=lang_code),
                                            "start_time": getattr(c, 'start_time', 0.0),
                                            "end_time": getattr(c, 'end_time', 0.0),
                                            "hook_time": getattr(c, 'hook_time', None),
                                            "virality_score": getattr(c, 'virality_score', 0),
                                            "key_quotes": getattr(c, 'key_quotes', []),
                                            "title_suggestion": sanitize_first_person_title(getattr(c, 'title_suggestion', ''), channel, lang=lang_code),
                                            "caption_suggestion": getattr(c, 'caption_suggestion', ''),
                                            "hashtag_suggestion": getattr(c, 'hashtag_suggestion', ''),
                                        }
                                        for c in raw_clips
                                    ]
                                }

                        if parsed_data is None and hasattr(resp_candidate, 'text') and resp_candidate.text:
                            parsed_data = parse_lenient_json_analysis(resp_candidate.text, channel, lang_code)

                        if parsed_data is not None:
                            clips_found = len(parsed_data.get('clips', []))
                            if clips_found == 0 and next_model_hint is not None:
                                logger.warning(f"{model_name} returned 0 clips ({pass_label}). Trying {next_model_hint}...")
                                out_state["error"] = Exception(f"{model_name} returned 0 clips")
                                break

                            out_state["data"] = parsed_data
                            out_state["model"] = model_name
                            return
                        else:
                            out_state["error"] = Exception(f"{model_name} returned empty or unparseable response")
                            break

                    except Exception as e:
                        out_state["error"] = e
                        err_str = str(e).lower()
                        logger.warning(f"Error from {model_name} ({pass_label}, attempt {attempt + 1}): {e}")

                        if "thinking" in err_str and "thinking_config" in gen_config_kwargs:
                            gen_config_kwargs.pop("thinking_config", None)
                            try:
                                resp_candidate = await asyncio.to_thread(
                                    gemini_client.models.generate_content,
                                    model=model_name,
                                    contents=prompt_str,
                                    config=types.GenerateContentConfig(**gen_config_kwargs)
                                )
                                out_state["error"] = None
                                parsed_data = None
                                if hasattr(resp_candidate, 'parsed') and resp_candidate.parsed is not None:
                                    parsed = resp_candidate.parsed
                                    raw_clips = getattr(parsed, 'clips', []) or []
                                    if raw_clips:
                                        parsed_data = {
                                            "summary": getattr(parsed, 'summary', ''),
                                            "clips": [
                                                {
                                                    **_clip_quality_fields(lambda k, d=None, _c=c: getattr(_c, k, d)),
                                                    "title": sanitize_first_person_title(getattr(c, 'title', ''), channel, lang=lang_code),
                                                    "start_time": getattr(c, 'start_time', 0.0),
                                                    "end_time": getattr(c, 'end_time', 0.0),
                                                    "hook_time": getattr(c, 'hook_time', None),
                                                    "virality_score": getattr(c, 'virality_score', 0),
                                                    "key_quotes": getattr(c, 'key_quotes', []),
                                                    "title_suggestion": sanitize_first_person_title(getattr(c, 'title_suggestion', ''), channel, lang=lang_code),
                                                    "caption_suggestion": getattr(c, 'caption_suggestion', ''),
                                                    "hashtag_suggestion": getattr(c, 'hashtag_suggestion', ''),
                                                }
                                                for c in raw_clips
                                            ]
                                        }
                                if parsed_data is None and hasattr(resp_candidate, 'text') and resp_candidate.text:
                                    parsed_data = parse_lenient_json_analysis(resp_candidate.text, channel, lang_code)
                                if parsed_data is not None:
                                    out_state["data"] = parsed_data
                                    out_state["model"] = model_name
                                    return
                            except Exception as e2:
                                out_state["error"] = e2
                                err_str = str(e2).lower()

                        if any(x in err_str for x in ('429', 'quota', 'resource exhausted', 'rate limit')):
                            out_state["quota_error"] = e
                            if gemini_quota.is_quota_error(err_str):
                                cooldown = gemini_quota.mark_exhausted(model_name, str(e))
                                logger.warning(f"{model_name} out of quota; skipping it for {int(cooldown // 60)} min.")
                            break
                        if gemini_quota.is_auth_error(err_str):
                            # A rejected key fails on every model; stop the chain.
                            auth_failed = True
                            break
                        if any(x in err_str for x in ('404', 'not found', 'not supported', '401', '403', 'invalid')):
                            break
                        is_timeout = any(x in err_str for x in ('504', 'deadline_exceeded', 'deadline expired', 'timed out', 'timeout'))
                        is_server_busy = is_timeout or any(x in err_str for x in ('503', 'unavailable', 'overloaded', '500', 'internal'))
                        if not is_server_busy:
                            break

                if next_model_hint is not None and not auth_failed:
                    yield _sse({
                        "step": 4,
                        "step_progress": 35,
                        "overall_progress": 76,
                        "stage": "Flash Fallback",
                        "detail": f"{model_name} unavailable ({pass_label}) — switching to {next_model_hint}...",
                        "model": next_model_hint,
                        "message": f"Switching to flash fallback model {next_model_hint}..."
                    })

        all_ai_clips = []
        collected_summary = ""
        successful_model = None
        last_error = None
        encountered_quota_error = None

        for w in windows:
            w_idx = w["window_index"]
            w_total = w["total_windows"]
            pass_label = f"Window {w_idx + 1}/{w_total}" if w_total > 1 else "Full Transcript"
            w_target = w["target_clips"]
            w_min = max(1, w_target - 1)
            w_max = w_target + 2

            win_prompt = _build_analysis_prompt(
                segment_lines=w["lines"],
                seg_start=w["start_time"],
                seg_end=w["end_time"],
                seg_target_count=w_target,
                seg_min_count=w_min,
                seg_max_count=w_max,
            )

            call_state: dict = {}
            async for sse_evt in _execute_ai_prompt(win_prompt, pass_label, len(w["lines"]), call_state):
                yield sse_evt

            if call_state.get("error"):
                last_error = call_state["error"]
            if call_state.get("quota_error"):
                encountered_quota_error = call_state["quota_error"]

            win_data = call_state.get("data")
            if win_data:
                if not collected_summary and win_data.get("summary"):
                    collected_summary = win_data["summary"]
                if call_state.get("model"):
                    successful_model = call_state["model"]
                all_ai_clips.extend(_guard_clips(win_data.get("clips")))

            if w_total > 1 and w_idx < w_total - 1:
                await asyncio.sleep(0.35)

        collected_clips = merge_and_deduplicate_clips(all_ai_clips)

        # Check for invalid API key before falling back
        if len(collected_clips) == 0:
            err_to_check = encountered_quota_error or last_error
            err_str = str(err_to_check).lower() if err_to_check else ""
            is_invalid_key = any(x in err_str for x in ('401', '403', 'api_key', 'invalid key', 'permission'))
            if is_invalid_key or not enriched_transcript:
                safe_err = mask_sensitive_text(str(err_to_check or "No transcript available."))
                if is_invalid_key:
                    yield _sse({
                        "error": f"Invalid or restricted API key ({safe_err}). Please verify your API key.",
                        "status": 401
                    })
                else:
                    yield _sse({
                        "error": f"AI analysis failed: {safe_err}",
                        "status": 500
                    })
                return

        # ── Deficit Check & Targeted AI Continuation Pass ─────────────────────
        min_acceptable = min_clips if not is_auto_clip_count else max(3, int(target_count_num * 0.7))
        if len(collected_clips) < min_acceptable and not encountered_quota_error:
            uncovered_gaps = find_uncovered_intervals(
                collected_clips, start_bound, end_bound, min_gap=min_target_duration
            )
            if uncovered_gaps:
                uncovered_lines = []
                for line_str in transcript_dump:
                    head = line_str.split(" ", 1)[0]
                    parts = head.split("|")
                    try:
                        ls = float(parts[0])
                        le = float(parts[1]) if len(parts) > 1 else ls
                    except (ValueError, IndexError):
                        continue
                    if any(max(ls, gs) < min(le, ge) for gs, ge in uncovered_gaps):
                        uncovered_lines.append(line_str)

                if uncovered_lines:
                    needed = max(1, target_count_num - len(collected_clips))
                    excluded_ranges = [
                        f"{int(c.get('start_time', 0))}-{int(c.get('end_time', 0))}s"
                        for c in collected_clips
                    ]
                    cont_prompt = _build_analysis_prompt(
                        segment_lines=uncovered_lines[:450],
                        seg_start=uncovered_gaps[0][0],
                        seg_end=uncovered_gaps[-1][1],
                        seg_target_count=needed,
                        seg_min_count=max(1, min(needed, min_acceptable - len(collected_clips))),
                        seg_max_count=needed + 2,
                        is_continuation=True,
                        excluded_ranges=excluded_ranges,
                    )
                    yield _sse({
                        "step": 4,
                        "step_progress": 82,
                        "overall_progress": 88,
                        "stage": "Deficit Continuation Pass",
                        "detail": f"AI returned {len(collected_clips)}/{target_count_num} clips — scanning uncovered segments for {needed} more...",
                        "model": successful_model or requested_model,
                        "message": f"Running continuation pass for {needed} additional clips..."
                    })
                    cont_state: dict = {}
                    async for sse_evt in _execute_ai_prompt(cont_prompt, "Continuation", min(450, len(uncovered_lines)), cont_state):
                        yield sse_evt
                    cont_data = cont_state.get("data")
                    if cont_data and cont_data.get("clips"):
                        if not collected_summary and cont_data.get("summary"):
                            collected_summary = cont_data["summary"]
                        if cont_state.get("model"):
                            successful_model = cont_state["model"]
                        collected_clips = merge_and_deduplicate_clips(
                            collected_clips + _guard_clips(cont_data["clips"])
                        )

        # ── Heatmap & Dialogue Gap-Fill Fallback (if AI failed or still below target) ──
        ai_clip_count = len(collected_clips)
        used_fallback_fill = False
        if (ai_clip_count == 0 or ai_clip_count < min_acceptable) and enriched_transcript:
            deficit = max(0, target_count_num - ai_clip_count)
            if deficit > 0:
                logger.info(
                    f"Synthesizing {deficit} fallback/gap-fill clips "
                    f"(AI produced {ai_clip_count}, target {target_count_num})..."
                )
                if ai_clip_count == 0:
                    yield _sse({
                        "step": 4,
                        "step_progress": 85,
                        "overall_progress": 89,
                        "stage": "Heatmap Fallback Synthesis",
                        "detail": f"AI tidak merespons — mengekstrak {deficit} klip otomatis dari Heatmap & Energi Dialog...",
                        "model": "Heatmap & Audio Engine (Fallback)",
                        "message": f"AI unavailable — synthesizing {deficit} clips from heatmap and transcript."
                    })
                    successful_model = "Heatmap & Audio Engine (Fallback)"
                fallback_clips = synthesize_fallback_clips(
                    enriched_transcript=enriched_transcript,
                    desired_count=deficit,
                    start_bound=start_bound,
                    end_bound=end_bound,
                    duration_pref=str(request.duration),
                    min_target_duration=min_target_duration,
                    max_target_duration=max_target_duration,
                    lang_code=lang_code,
                    existing_clips=collected_clips,
                )
                if fallback_clips:
                    used_fallback_fill = True
                    collected_clips = merge_and_deduplicate_clips(collected_clips + _guard_clips(fallback_clips))

        # Clips the AI judged incomplete, or that open on a channel intro, go last so
        # they are the first to be dropped when trimming to the requested count.
        collected_clips = order_by_quality(collected_clips)

        # ── Follow-up passes: global ranking across the whole video, then boundary polish ──
        llm_passes_enabled = os.getenv("CHEATCLIP_LLM_PASSES", "1").strip() != "0"
        ai_produced = ai_clip_count > 0 and successful_model and "Fallback" not in str(successful_model)
        if llm_passes_enabled and ai_produced and not encountered_quota_error and len(collected_clips) >= 2:
            llm_kwargs = dict(
                provider=api_provider,
                gemini_client=gemini_client,
                gemini_models=[successful_model] + [m for m in (cached_gemini_models_chain or []) if m != successful_model],
                openrouter_key=openrouter_key,
                openrouter_model=str(successful_model),
                custom_base_url=custom_base_url,
                custom_api_key=custom_api_key,
                custom_model=custom_model,
            )
            pass_limit = len(collected_clips) if is_auto_clip_count else min(len(collected_clips), max_clips)

            yield _sse({
                "step": 4, "step_progress": 90, "overall_progress": 92,
                "stage": "Global Editor Ranking",
                "detail": f"Comparing {len(collected_clips)} candidates across the whole video...",
                "model": successful_model,
                "message": f"Ranking {len(collected_clips)} candidates across the whole video...",
            })
            rank_prompt = build_rank_prompt(
                collected_clips, prompt_lines, pass_limit,
                focus=(request.custom_prompt or "").strip(), language_name=lang_name,
            )
            rank_resp = await call_llm_json(rank_prompt, **llm_kwargs)
            min_keep = max(1, min(len(collected_clips), min_acceptable))
            collected_clips = apply_rank(collected_clips, rank_resp, min_keep=min_keep)
            if rank_resp is None:
                logger.info("Global ranking pass skipped (no usable response).")

            polish_targets = collected_clips[:pass_limit]
            polish_prompt, allowed = build_polish_prompt(
                polish_targets, prompt_lines, min_target_duration, max_target_duration + boundary_grace,
            )
            if allowed:
                yield _sse({
                    "step": 4, "step_progress": 94, "overall_progress": 94,
                    "stage": "Boundary Polish",
                    "detail": f"Checking the first and last line of {len(allowed)} clips...",
                    "model": successful_model,
                    "message": f"Polishing clip boundaries for {len(allowed)} clips...",
                })
                polish_resp = await call_llm_json(polish_prompt, **llm_kwargs)
                polished = apply_polish(
                    polish_targets, polish_resp, prompt_lines, allowed,
                    min_target_duration, max_target_duration + boundary_grace,
                )
                collected_clips = merge_and_deduplicate_clips(polished) + collected_clips[pass_limit:]
                if any(c.get("global_rank") for c in collected_clips):
                    collected_clips.sort(key=lambda c: (c.get("global_rank") is None, c.get("global_rank") or 0))

        # Enforce target upper bound for custom counts
        if not is_auto_clip_count and len(collected_clips) > max_clips:
            collected_clips = collected_clips[:target_count_num]

        if not collected_summary:
            if lang_code == 'id':
                collected_summary = f"[Mode Cepat / Fallback Heatmap] {len(collected_clips)} klip diekstrak otomatis dari puncak retensi penonton & transkrip dialog. #viral #highlights"
            else:
                collected_summary = f"[Heatmap Fallback Mode] {len(collected_clips)} clips were extracted from audience retention peaks & dialogue transcript. #viral #highlights"
        elif used_fallback_fill and ai_clip_count > 0:
            added = max(0, len(collected_clips) - ai_clip_count)
            if added > 0:
                note = (
                    f" ({ai_clip_count} klip dari AI + {added} klip pelengkap dari Heatmap/Dialog)"
                    if lang_code == 'id'
                    else f" ({ai_clip_count} AI clips + {added} Heatmap/Dialogue gap-fill clips)"
                )
                collected_summary = f"{collected_summary}{note}"

        if feasibility_note:
            collected_summary = f"{collected_summary} [{feasibility_note}]"

        analysis_data = {
            "summary": collected_summary,
            "clips": collected_clips,
        }

        clip_count = len(analysis_data.get('clips', []))
        yield _sse({
            "step": 4,
            "step_progress": 98,
            "overall_progress": 98,
            "stage": "Clip Verification & Alignment",
            "detail": f"Verified {clip_count} clip segments with precise video timestamps and key quotes in {lang_name}.",
            "model": successful_model or requested_model,
            "message": f"Found {clip_count} viral clip candidates ({lang_name}) with {successful_model or requested_model} — reconstructing transcripts..."
        })
        logger.info(f"Gemini analysis complete with {successful_model or requested_model}. Found {clip_count} clips in {lang_name}.")

        # Reconstruct clip transcripts from enriched_transcript
        final_clips = []
        for raw_clip in analysis_data.get('clips', []):
            start = raw_clip.get('start_time', 0.0)
            end   = raw_clip.get('end_time', 0.0)
            hook  = raw_clip.get('hook_time')
            if hook is None or not (start <= hook <= end):
                hook = start
            
            # Enforce max duration constraint (e.g. 90s max for auto). The boundary
            # guards may run a few seconds over so the last sentence can finish.
            if (end - start) > max_target_duration + boundary_grace:
                max_end = start + max_target_duration
                best_end = max_end
                for l in enriched_transcript:
                    l_end = float(l.get('end', 0.0))
                    if start + min_target_duration <= l_end <= max_end:
                        best_end = l_end
                end = best_end

            # Enforce minimum duration constraint: expand micro-clips (e.g. 3s, 5s) to at least min_target_duration
            clip_dur = end - start
            if clip_dur < min_target_duration:
                deficit = min_target_duration - clip_dur
                expand_backward = deficit / 2.0
                expand_forward = deficit / 2.0
                
                # Check video start/end boundaries
                new_start = max(start_bound, start - expand_backward)
                new_end = min(end_bound, end + expand_forward)

                # Snap new_start backward to previous sentence/dialogue line start if available
                matching_starts = [
                    float(l.get('start', 0.0)) for l in enriched_transcript
                    if start_bound <= float(l.get('start', 0.0)) <= new_start + 1.5
                ]
                if matching_starts:
                    new_start = min(matching_starts, key=lambda s_val: abs(s_val - new_start))

                # Snap new_end forward to subsequent sentence/dialogue line end if available
                matching_ends = [
                    float(l.get('end', 0.0)) for l in enriched_transcript
                    if new_end - 1.5 <= float(l.get('end', 0.0)) <= end_bound
                ]
                if matching_ends:
                    new_end = min(matching_ends, key=lambda e_val: abs(e_val - new_end))

                # Ensure minimum length is satisfied
                if (new_end - new_start) >= min_target_duration or (new_end - new_start) > clip_dur:
                    start = round(new_start, 2)
                    end = round(new_end, 2)

            if hook is None or not (start <= hook <= end):
                hook = start
            
            clip_lines = [
                line.get("text", "")
                for line in enriched_transcript
                if max(line.get("start", 0.0), start) < min(line.get("end", 0.0), end)
            ]
            
            # Ensure hashtags are always lowercase
            caption_sug = lowercase_hashtags_in_string(raw_clip.get('caption_suggestion', ''))
            hashtag_sug = lowercase_hashtags_in_string(raw_clip.get('hashtag_suggestion', ''))
            
            final_clips.append(ViralClip(
                title=sanitize_first_person_title(raw_clip.get('title', ''), channel, lang=lang_code),
                start_time=start,
                end_time=end,
                hook_time=hook,
                virality_score=raw_clip.get('virality_score', 0),
                key_quotes=raw_clip.get('key_quotes') or [],
                transcript=" ".join(clip_lines),
                title_suggestion=sanitize_first_person_title(raw_clip.get('title_suggestion', ''), channel, lang=lang_code),
                caption_suggestion=caption_sug,
                hashtag_suggestion=hashtag_sug,
                quality_flags=list(raw_clip.get('quality_flags') or []),
                global_rank=raw_clip.get('global_rank'),
                polished=bool(raw_clip.get('polished')),
            ))

        # Enforce max constraint of ~200 clips for auto clip count
        if is_auto_clip_count and len(final_clips) > 200:
            final_clips = final_clips[:200]

        response_heatmap = [
            HeatmapPoint(
                start_time=float(pt.get('start_time', 0.0)),
                end_time=float(pt.get('end_time', 0.0)),
                value=float(pt.get('value', 0.0))
            )
            for pt in (heatmap or [])
        ]

        response_transcript = [
            TranscriptLine(
                start=float(line["start"]),
                end=float(line["end"]),
                text=line["text"],
                engagement=line.get("engagement"),
                words=line.get("words"),
                reactions=line.get("reactions"),
            )
            for line in enriched_transcript
        ]

        # Ensure hashtags are lowercase in the overall summary
        clean_summary = lowercase_hashtags_in_string(analysis_data.get("summary", ""))

        final_result = AnalyzeResponse(
            compile_mode=compile_mode,
            video_id=video_id,
            title=title,
            channel=channel,
            duration=duration,
            heatmap=response_heatmap,
            summary=clean_summary,
            clips=final_clips,
            transcript=response_transcript,
            model=successful_model or requested_model,
            video_url=video_url,
            source_type=source_type
        )

        yield _sse({"done": True, "result": final_result.model_dump()})

    async def _with_sse_keepalive(inner_gen, interval: float = 3.0):
        """Relay SSE chunks from inner_gen while emitting periodic keepalives and catching unhandled errors."""
        queue: asyncio.Queue = asyncio.Queue()
        _SENTINEL = object()

        async def _producer():
            try:
                async for item in inner_gen:
                    await queue.put(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in analyze_video SSE stream")
                await queue.put(_sse({"error": f"Analysis error: {str(exc)}", "status": 500}))
            finally:
                await queue.put(_SENTINEL)

        producer_task = asyncio.create_task(_producer())
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=interval)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is _SENTINEL:
                    break
                yield item
        finally:
            if not producer_task.done():
                producer_task.cancel()
                try:
                    await producer_task
                except (asyncio.CancelledError, Exception):
                    pass

    return StreamingResponse(
        _with_sse_keepalive(stream()),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection":    "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )
