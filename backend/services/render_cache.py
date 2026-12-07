"""Reuse finished renders when the same clip is rendered again with the same settings.

The cache key covers the source, the clip range and text, every render
setting, the transcript lines inside the clip, the size/mtime of any
uploaded asset (music, sound effect, watermark), and a fingerprint of the
rendering code, so changing any of them (including updating the app)
produces a fresh render.
"""

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

CACHE_SCHEMA = "render-v1"
_ASSET_FIELDS = ("bgm_file_path", "hook_sfx_file_path", "watermark_file_path")
_BACKEND_DIR = Path(__file__).resolve().parent.parent
# Source files whose changes alter the rendered video.
_ENGINE_SOURCES = (
    "video_engine.py",
    "video/*.py",
    "services/render_service.py",
    "services/caption_parser.py",
    "services/local_transcribe.py",
)
_engine_fingerprint: Optional[str] = None


def engine_fingerprint() -> str:
    """Hash of the rendering code, computed once per process."""
    global _engine_fingerprint
    if _engine_fingerprint is None:
        h = hashlib.sha256()
        for pattern in _ENGINE_SOURCES:
            for path in sorted(_BACKEND_DIR.glob(pattern)):
                try:
                    h.update(path.relative_to(_BACKEND_DIR).as_posix().encode("utf-8"))
                    h.update(path.read_bytes())
                except OSError:
                    continue
        _engine_fingerprint = h.hexdigest()[:16]
    return _engine_fingerprint


def _file_signature(path: Optional[str]) -> Optional[List[Any]]:
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return [path, None]
    return [path, st.st_size, int(st.st_mtime)]


def render_cache_key(
    target_url: str,
    clip: Dict[str, Any],
    settings: Dict[str, Any],
    transcript: Optional[List[Dict[str, Any]]],
    total_clips: int,
) -> str:
    start = float(clip.get("start_time", 0.0))
    end = float(clip.get("end_time", start))
    lines = [
        [round(float(line.get("start", 0.0)), 2), round(float(line.get("end", 0.0)), 2), str(line.get("text", ""))]
        for line in (transcript or [])
        if float(line.get("end", 0.0)) >= start - 1.0 and float(line.get("start", 0.0)) <= end + 1.0
    ]
    payload = {
        "schema": CACHE_SCHEMA,
        "engine": engine_fingerprint(),
        "source": target_url,
        "start": round(start, 3),
        "end": round(end, 3),
        "titles": [clip.get(k) for k in ("custom_title", "title_suggestion", "title")],
        "settings": settings,
        "assets": [_file_signature(settings.get(k)) for k in _ASSET_FIELDS],
        "transcript": lines,
        "total_clips": total_clips,
    }
    raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _meta_path(cache_dir: Path, key: str) -> Path:
    return cache_dir / f"{key}.json"


def lookup(cache_dir: Path, key: str, is_valid) -> Optional[str]:
    """Return the cached output path when it still exists and is a valid MP4."""
    meta = _meta_path(cache_dir, key)
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    path = data.get("output_path")
    if path and os.path.exists(path) and is_valid(path):
        return path
    try:
        meta.unlink()
    except OSError:
        pass
    return None


def store(cache_dir: Path, key: str, output_path: str) -> None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        _meta_path(cache_dir, key).write_text(json.dumps({"output_path": output_path}), encoding="utf-8")
    except OSError:
        pass


def materialize(cached_path: str, out_path: str) -> None:
    """Make out_path a copy of the cached render (hard link when possible)."""
    if os.path.abspath(cached_path) == os.path.abspath(out_path):
        return
    try:
        if os.path.exists(out_path):
            os.unlink(out_path)
        os.link(cached_path, out_path)
    except OSError:
        shutil.copyfile(cached_path, out_path)
