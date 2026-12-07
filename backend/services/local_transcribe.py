"""Alternative engines for transcribing uploads and caption-less videos, plus a result cache.

LOCAL_TRANSCRIBE_PROVIDER picks the engine:
  whisper         openai-whisper on this machine (the original engine, default)
  faster_whisper  faster-whisper on this machine (CTranslate2; several times faster on CPU)
  groq            Groq Cloud Whisper (needs GROQ_API_KEY; audio is sent to Groq)

Every engine returns the same line shape as the original:
[{"text", "start", "duration"}], plus "words" when word timings are available.
Results are cached per file content + engine + language, so analyzing the
same upload again skips transcription.
"""

import hashlib
import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("cheat-clip-pro.transcribe")

PROVIDERS = ("whisper", "faster_whisper", "groq")
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL_DEFAULT = "whisper-large-v3-turbo"
GROQ_CHUNK_SECONDS = 1200          # 20 min of 24 kbps Opus is ~3.6 MB, under Groq's 25 MB limit
GROQ_MAX_BYTES = 24 * 1024 * 1024
CACHE_VERSION = "v1"

Progress = Optional[Callable[[str, str, int], None]]


def selected_provider() -> str:
    value = os.getenv("LOCAL_TRANSCRIBE_PROVIDER", "").strip().lower().replace("-", "_")
    return value if value in PROVIDERS else "whisper"


# ── Cache ────────────────────────────────────────────────────────────────────

def _file_fingerprint(path: Path) -> str:
    """Hash of size + first/last 1 MB: cheap, and changes when the content changes."""
    h = hashlib.sha256()
    size = path.stat().st_size
    h.update(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(1024 * 1024))
        if size > 2 * 1024 * 1024:
            f.seek(-1024 * 1024, os.SEEK_END)
            h.update(f.read(1024 * 1024))
    return h.hexdigest()[:32]


def cache_path(cache_dir: Path, file_path: Path, provider: str, language: Optional[str]) -> Path:
    key = f"{CACHE_VERSION}_{_file_fingerprint(file_path)}_{provider}_{language or 'auto'}"
    return cache_dir / f"{key}.json"


def load_cached(path: Path) -> Optional[List[Dict[str, Any]]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) and data else None


def save_cached(path: Path, lines: List[Dict[str, Any]]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(lines, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        logger.warning(f"Could not write transcript cache: {e}")


# ── Shared helpers ───────────────────────────────────────────────────────────

def segments_to_lines(segments: List[Dict[str, Any]], offset: float = 0.0) -> List[Dict[str, Any]]:
    """Convert {start, end, text, words?} segments into transcript lines."""
    lines = []
    for seg in segments:
        text = str(seg.get("text", "")).strip()
        if not text:
            continue
        start = float(seg.get("start", 0.0)) + offset
        end = float(seg.get("end", start)) + offset
        line: Dict[str, Any] = {
            "text": text,
            "start": round(start, 2),
            "duration": round(max(0.4, end - start), 2),
        }
        words = [
            {"word": str(w.get("word", "")).strip(),
             "start": round(float(w.get("start", 0.0)) + offset, 3),
             "end": round(float(w.get("end", w.get("start", 0.0))) + offset, 3)}
            for w in seg.get("words") or []
            if str(w.get("word", "")).strip()
        ]
        if words:
            line["words"] = words
        lines.append(line)
    return lines


def _initial_prompt(language: Optional[str]) -> str:
    if language == "id":
        return ("Transkrip percakapan video bilingual Bahasa Indonesia dan English (bahasa gaul, campur). "
                "Pertahankan ejaan istilah teknologi, gaming, dan kata serapan bahasa Inggris.")
    if language == "en":
        return "Video dialogue transcript in English. Conversational, gaming, slang, and clear speech."
    return "Transkrip video percakapan bilingual Bahasa Indonesia dan English."


# ── faster-whisper ───────────────────────────────────────────────────────────

_FW_MODEL = None


def transcribe_faster_whisper(path: Path, language: Optional[str], progress: Progress = None) -> List[Dict[str, Any]]:
    global _FW_MODEL
    from faster_whisper import WhisperModel  # optional dependency

    if _FW_MODEL is None:
        size = os.getenv("LOCAL_WHISPER_MODEL", "").strip() or "small"
        device = os.getenv("LOCAL_WHISPER_DEVICE", "").strip() or "auto"
        compute = "int8" if device in ("cpu", "auto") else "float16"
        _FW_MODEL = WhisperModel(size, device=device, compute_type=compute)
    if progress:
        progress("Running faster-whisper", f"Transcribing {path.name} with faster-whisper...", 30)
    vad = os.getenv("LOCAL_WHISPER_VAD_FILTER", "false").strip().lower() == "true"
    seg_iter, _info = _FW_MODEL.transcribe(
        str(path),
        language=language if language in ("id", "en") else None,
        word_timestamps=True,
        condition_on_previous_text=False,
        initial_prompt=_initial_prompt(language),
        vad_filter=vad,
    )
    segments = []
    for seg in seg_iter:
        segments.append({
            "start": seg.start,
            "end": seg.end,
            "text": seg.text,
            "words": [{"word": w.word, "start": w.start, "end": w.end} for w in (seg.words or [])],
        })
    return segments_to_lines(segments)


# ── Groq Cloud Whisper ───────────────────────────────────────────────────────

def _probe_duration(path: Path) -> float:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30,
        ).stdout.strip()
        return float(out or 0.0)
    except (subprocess.SubprocessError, ValueError):
        return 0.0


def _extract_opus_chunks(path: Path, tmp_dir: str, chunk_seconds: int = GROQ_CHUNK_SECONDS) -> List[Tuple[str, float]]:
    """Compress audio to 24 kbps mono Opus chunks; returns [(chunk path, start offset)]."""
    total = _probe_duration(path)
    offsets = [0.0] if total <= chunk_seconds else [float(s) for s in range(0, int(total) + 1, chunk_seconds)]
    chunks = []
    for i, start in enumerate(offsets):
        out = os.path.join(tmp_dir, f"chunk_{i:03d}.ogg")
        cmd = ["ffmpeg", "-v", "error", "-y", "-ss", f"{start:.2f}", "-i", str(path),
               "-t", str(chunk_seconds), "-vn", "-ac", "1", "-ar", "16000",
               "-c:a", "libopus", "-b:a", "24k", out]
        subprocess.run(cmd, check=True, timeout=900)
        if os.path.exists(out) and os.path.getsize(out) > 0:
            chunks.append((out, start))
    return chunks


def transcribe_groq(path: Path, language: Optional[str], progress: Progress = None) -> List[Dict[str, Any]]:
    import requests

    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is not set. Add it to backend/.env or choose another LOCAL_TRANSCRIBE_PROVIDER.")
    model = os.getenv("GROQ_WHISPER_MODEL", "").strip() or GROQ_MODEL_DEFAULT
    base = (os.getenv("GROQ_BASE_URL", "").strip() or "https://api.groq.com/openai/v1").rstrip("/")
    url = f"{base}/audio/transcriptions"

    lines: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="groq_") as tmp:
        chunks = _extract_opus_chunks(path, tmp)
        for n, (chunk, offset) in enumerate(chunks, start=1):
            if os.path.getsize(chunk) > GROQ_MAX_BYTES:
                raise RuntimeError("Compressed audio chunk exceeds Groq's upload limit.")
            if progress:
                progress("Groq Cloud Whisper", f"Uploading audio chunk {n}/{len(chunks)} to Groq...", min(90, 30 + n * 50 // max(1, len(chunks))))
            data = [
                ("model", model),
                ("response_format", "verbose_json"),
                ("timestamp_granularities[]", "segment"),
                ("timestamp_granularities[]", "word"),
                ("temperature", "0"),
                ("prompt", _initial_prompt(language)[:800]),
            ]
            if language in ("id", "en"):
                data.append(("language", language))
            with open(chunk, "rb") as f:
                resp = requests.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    data=data,
                    files={"file": (os.path.basename(chunk), f, "audio/ogg")},
                    timeout=300,
                )
            if resp.status_code != 200:
                raise RuntimeError(f"Groq transcription failed ({resp.status_code}): {resp.text[:300]}")
            body = resp.json()
            segments = body.get("segments") or []
            words = body.get("words") or []
            # Groq returns words at the top level; attach them to their segments.
            for seg in segments:
                s, e = float(seg.get("start", 0.0)), float(seg.get("end", 0.0))
                seg["words"] = [w for w in words if s - 0.05 <= float(w.get("start", 0.0)) < e + 0.05]
            lines.extend(segments_to_lines(segments, offset=offset))
    return lines


# ── Dispatcher ───────────────────────────────────────────────────────────────

def transcribe_with_provider(
    file_path: Path,
    language: Optional[str],
    cache_dir: Path,
    fallback: Callable[[], List[Dict[str, Any]]],
    progress: Progress = None,
    provider: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Transcribe with the selected engine, using the cache; fall back to `fallback` on failure."""
    provider = provider or selected_provider()
    path = Path(file_path)
    cpath = cache_path(cache_dir, path, provider, language)
    cached = load_cached(cpath)
    if cached:
        logger.info(f"Transcript cache hit ({provider}) for {path.name}")
        if progress:
            progress("Transcript Cache", f"Reusing earlier {provider} transcript of {path.name}.", 95)
        return cached

    lines: List[Dict[str, Any]] = []
    if provider == "faster_whisper":
        try:
            lines = transcribe_faster_whisper(path, language, progress)
        except ImportError:
            logger.warning("faster-whisper is not installed (pip install faster-whisper); using openai-whisper.")
        except Exception as e:
            logger.warning(f"faster-whisper failed ({e}); using openai-whisper.")
    elif provider == "groq":
        try:
            lines = transcribe_groq(path, language, progress)
        except Exception as e:
            logger.warning(f"Groq transcription failed ({e}); using local openai-whisper.")

    if not lines:
        lines = fallback()
        provider_used = "whisper"
    else:
        provider_used = provider
    if lines:
        save_cached(cache_path(cache_dir, path, provider_used, language), lines)
    return lines
