from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
import zipfile
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse

from backend.config import (
    ACTIVE_ENCODER_NAME,
    EXPORTS_DIR,
    detect_hardware_support,
    logger,
)
from backend.schemas.render import (
    RenderBatchRequest,
    RenderSettingsModel,
    RetryBatchRequest,
)
from backend.services.render_service import (
    BATCH_REQUESTS,
    RENDER_BATCHES,
    CANCELLED_BATCH_IDS,
    cancel_batch_rendering,
    is_batch_cancelled,
    process_batch_rendering,
    process_batch_retry,
    save_render_batches,
)

router = APIRouter(tags=["Render"])


@router.post("/api/render-batch")
async def start_batch_render(request: RenderBatchRequest, background_tasks: BackgroundTasks):
    if not request.clips:
        raise HTTPException(status_code=400, detail="No clips provided for rendering")

    batch_id = f"batch_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    CANCELLED_BATCH_IDS.discard(batch_id)

    is_merged = bool(request.settings and getattr(request.settings, "render_mode", "separate") == "merged")
    pfx = (request.settings.title_prefix or "") if request.settings else ""
    sfx = (request.settings.title_suffix or "") if request.settings else ""

    clips_status = []
    if is_merged:
        raw_comp_title = (request.settings.compilation_title or "").strip()
        if not raw_comp_title:
            first_clip = request.clips[0]
            first_base = (first_clip.get("custom_title") or first_clip.get("title_suggestion") or first_clip.get("title") or "Highlight Video").strip()
            raw_comp_title = f"{first_base} (Merged)"
        full_comp_title = f"{pfx}{raw_comp_title}{sfx}".strip() if (pfx or sfx) else raw_comp_title
        clips_status.append({
            "clip_index": 0,
            "title": full_comp_title,
            "base_title": raw_comp_title,
            "status": "pending",
            "progress_percent": 0,
            "is_merged": True,
            "segments_count": len(request.clips)
        })
        RENDER_BATCHES[batch_id] = {
            "batch_id": batch_id,
            "total_clips": 1,
            "current_clip_index": 0,
            "overall_status": "running",
            "clips": clips_status,
            "zip_url": None,
            "is_merged": True,
            "merged_segments_count": len(request.clips)
        }
    else:
        for idx, c in enumerate(request.clips):
            base_t = (c.get("custom_title") or c.get("title_suggestion") or c.get("title") or f"Clip {idx+1}").strip()
            full_t = f"{pfx}{base_t}{sfx}".strip() if (pfx or sfx) else base_t
            clips_status.append({
                "clip_index": idx,
                "title": full_t,
                "base_title": base_t,
                "status": "pending",
                "progress_percent": 0
            })
        RENDER_BATCHES[batch_id] = {
            "batch_id": batch_id,
            "total_clips": len(request.clips),
            "current_clip_index": 0,
            "overall_status": "running",
            "clips": clips_status,
            "zip_url": None,
            "is_merged": False
        }

    BATCH_REQUESTS[batch_id] = request
    save_render_batches()

    background_tasks.add_task(process_batch_rendering, batch_id, request)
    return {"batch_id": batch_id, "total_clips": 1 if is_merged else len(request.clips), "is_merged": is_merged}


@router.post("/api/render-batch/{batch_id}/cancel")
async def cancel_batch_rendering_endpoint(batch_id: str):
    if batch_id not in RENDER_BATCHES:
        raise HTTPException(status_code=404, detail="Batch not found")

    batch = RENDER_BATCHES[batch_id]
    curr_status = batch.get("overall_status")
    if curr_status in ["completed", "error", "cancelled"]:
        return {
            "status": "ignored",
            "message": f"Batch is not actively running (status: {curr_status})",
            "batch_id": batch_id,
        }

    cancel_batch_rendering(batch_id)
    return {
        "status": "cancelled",
        "message": "Render batch cancelled successfully",
        "batch_id": batch_id,
    }


@router.post("/api/render-batch/{batch_id}/retry")
async def retry_batch_rendering(
    batch_id: str,
    background_tasks: BackgroundTasks,
    body: Optional[RetryBatchRequest] = None
):
    if batch_id not in RENDER_BATCHES:
        raise HTTPException(status_code=404, detail="Batch not found")
    batch = RENDER_BATCHES[batch_id]
    if batch_id not in BATCH_REQUESTS:
        raise HTTPException(status_code=400, detail="Batch configuration expired. Please start a new render.")

    CANCELLED_BATCH_IDS.discard(batch_id)

    if batch.get("overall_status") == "running":
        # Check if any clip is actively running
        running = any(c.get("status") in ["downloading", "transcribing", "rendering"] for c in batch.get("clips", []))
        if running:
            raise HTTPException(status_code=400, detail="Batch is currently rendering. Please wait for the current clip to finish.")

    req = BATCH_REQUESTS[batch_id]
    if body and body.cookies:
        req.cookies = body.cookies
    indices_to_retry: List[int] = []
    if body and body.clip_indices:
        indices_to_retry = [i for i in body.clip_indices if 0 <= i < len(batch["clips"])]
    else:
        indices_to_retry = [i for i, c in enumerate(batch["clips"]) if c.get("status") in ["error", "cancelled"]]

    if not indices_to_retry:
        raise HTTPException(status_code=400, detail="No failed clips to retry in this batch.")

    for idx in indices_to_retry:
        batch["clips"][idx]["status"] = "pending"
        batch["clips"][idx]["progress_percent"] = 0
        batch["clips"][idx]["error_message"] = None
        batch["clips"][idx]["error"] = None

    batch["overall_status"] = "running"
    batch["error_message"] = None
    batch["warning_message"] = None

    background_tasks.add_task(process_batch_retry, batch_id, indices_to_retry)
    return {
        "status": "started",
        "batch_id": batch_id,
        "retrying_clips": indices_to_retry
    }


@router.get("/api/render-progress/{batch_id}")
async def get_render_progress(batch_id: str):
    if batch_id not in RENDER_BATCHES:
        raise HTTPException(status_code=404, detail="Batch not found")

    async def stream():
        last_sent_json = None
        idle_count = 0
        while True:
            batch = RENDER_BATCHES.get(batch_id)
            if not batch:
                break
            batch_json = json.dumps(batch)
            if batch_json != last_sent_json:
                yield f"data: {batch_json}\n\n"
                last_sent_json = batch_json
                idle_count = 0
            else:
                idle_count += 1
                # Send SSE keep-alive comment every 5 iterations (~2.5s) to prevent client/proxy timeout during lag
                if idle_count % 5 == 0:
                    yield ": keep-alive\n\n"
            if batch.get("overall_status") in ["completed", "error", "cancelled"]:
                # Yield final state once and break
                yield f"data: {batch_json}\n\n"
                break
            await asyncio.sleep(0.5)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


def _is_safe_export_path(target_path: Path, allowed_roots: List[Path]) -> bool:
    try:
        resolved = target_path.resolve()
        return any(resolved == root.resolve() or resolved.is_relative_to(root.resolve()) for root in allowed_roots)
    except Exception:
        return False


def _sanitize_header_filename(name: str) -> str:
    return re.sub(r'[\r\n"\\]', "", name).strip() or "download.mp4"


@router.get("/api/download-rendered/{file_name}")
def download_rendered_file(
    file_name: str,
    title: Optional[str] = None,
    inline: bool = False,
    request: Request = None
):
    safe_name = os.path.basename(file_name)
    file_path = EXPORTS_DIR / safe_name
    if not file_path.exists() or not _is_safe_export_path(file_path, [EXPORTS_DIR]):
        raise HTTPException(status_code=404, detail="Rendered clip not found")

    # If title provided, sanitize and use as download filename
    dl_filename = safe_name
    if title and title.strip():
        clean_title = re.sub(r'[\\/*?:"<>|\r\n]', "", title.strip())
        if clean_title:
            dl_filename = f"{clean_title}.mp4" if not clean_title.lower().endswith(".mp4") else clean_title
    dl_filename = _sanitize_header_filename(dl_filename)

    range_header = request.headers.get("range") if request else None
    if inline or range_header:
        headers = {
            "Content-Disposition": f'inline; filename="{dl_filename}"',
            "Accept-Ranges": "bytes"
        }
        return FileResponse(file_path, media_type="video/mp4", headers=headers)

    return FileResponse(file_path, media_type="video/mp4", filename=dl_filename)


@router.get("/api/download-batch-zip/{batch_id}")
def download_batch_zip(batch_id: str):
    clean_id = re.sub(r'[^a-zA-Z0-9_-]', '_', os.path.basename(batch_id))
    safe_name = f"cheat_clip_pro_{clean_id}.zip"
    file_path = EXPORTS_DIR / safe_name
    if not _is_safe_export_path(file_path, [EXPORTS_DIR]):
        raise HTTPException(status_code=400, detail="Invalid batch id")
    if not file_path.exists():
        # Attempt to package any completed clips for this batch on the fly
        job = RENDER_BATCHES.get(batch_id)
        if job and job.get("clips"):
            try:
                title_counts: Dict[str, int] = {}
                with zipfile.ZipFile(file_path, "w", zipfile.ZIP_DEFLATED) as zipf:
                    for c in job["clips"]:
                        c_out = c.get("output_path")
                        if not c_out and c.get("download_url"):
                            fname = os.path.basename(c["download_url"].split("/")[-1])
                            c_out = str(EXPORTS_DIR / fname)
                        if c_out and os.path.exists(c_out) and _is_safe_export_path(Path(c_out), [EXPORTS_DIR]):
                            raw_title = (c.get("title") or "").strip()
                            clean_title = re.sub(r'[\\/*?:"<>|\r\n]', "", raw_title) or os.path.splitext(os.path.basename(c_out))[0]
                            count = title_counts.get(clean_title, 0)
                            title_counts[clean_title] = count + 1
                            arc_name = f"{clean_title}.mp4" if count == 0 else f"{clean_title} ({count}).mp4"
                            zipf.write(c_out, arcname=arc_name)
            except Exception as e:
                logger.error(f"Error packaging batch zip on the fly: {e}")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Batch zip file not found")
    return FileResponse(file_path, media_type="application/zip", filename=safe_name)


@router.get("/api/hardware-accel")
def get_hardware_acceleration_status():
    """Returns detected GPU/CPU hardware acceleration options and recommendations."""
    support = detect_hardware_support()
    rec = support.get("recommended", "cpu")
    gpu_name = support.get("gpu_name")
    nvenc_sub = f"{gpu_name} (NVENC)" if (gpu_name and "geforce" in gpu_name.lower() or "rtx" in (gpu_name or "").lower() or "gtx" in (gpu_name or "").lower() or "nvidia" in (gpu_name or "").lower()) else "GeForce & RTX Hardware Acceleration"
    return {
        "status": "success",
        "active_default": ACTIVE_ENCODER_NAME,
        "recommended": rec,
        "gpu_name": gpu_name,
        "support": support,
        "options": [
            {
                "id": "auto",
                "label": "Auto Detect",
                "sub": f"Recommended ({rec.upper()})",
                "available": True,
            },
            {
                "id": "nvenc",
                "label": "NVIDIA NVENC",
                "sub": nvenc_sub,
                "available": support.get("nvenc", False),
            },
            {
                "id": "amf",
                "label": "AMD AMF",
                "sub": "Radeon RX & APU Hardware Acceleration",
                "available": support.get("amf", False),
            },
            {
                "id": "qsv",
                "label": "Intel QuickSync",
                "sub": "Intel Arc & UHD Hardware Acceleration",
                "available": support.get("qsv", False),
            },
            {
                "id": "cpu",
                "label": "CPU Software (libx264)",
                "sub": "Multi-threaded CPU (100% Universal)",
                "available": True,
            },
        ],
    }
