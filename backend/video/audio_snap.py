"""Nudge clip edges into the nearest audio pause.

A clip cut exactly on transcript timestamps often starts with the tail of the
previous word or ends on the first syllable of the next sentence. This looks
inside the first and last few hundred milliseconds of the downloaded clip for
a real pause (a run of quiet audio, not a single quiet frame inside a word)
and returns how much to trim from each edge. It only ever trims, so the
download does not need extra padding.
"""

import logging
import subprocess
from typing import List, Optional, Tuple

logger = logging.getLogger("cheat-clip-pro.audio-snap")

SAMPLE_RATE = 8000
FRAME_SECONDS = 0.02
SEARCH_SECONDS = 0.35
MIN_PAUSE_FRAMES = 3          # 60 ms of quiet counts as a pause
QUIET_RATIO = 0.25            # quiet = below 25% of the clip's median loudness
MIN_CLIP_AFTER_TRIM = 3.0


def read_rms_frames(path: str, frame_seconds: float = FRAME_SECONDS) -> List[float]:
    """Decode the clip's audio to mono 8 kHz and return per-frame RMS values."""
    import numpy as np

    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
         "-f", "s16le", "-"],
        capture_output=True, timeout=120,
    )
    if res.returncode != 0 or not res.stdout:
        return []
    pcm = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32)
    n = max(1, int(SAMPLE_RATE * frame_seconds))
    usable = (len(pcm) // n) * n
    if usable == 0:
        return []
    frames = pcm[:usable].reshape(-1, n)
    return np.sqrt((frames ** 2).mean(axis=1)).tolist()


def _quiet_runs(values: List[float], threshold: float, first: int, last: int) -> List[Tuple[int, int]]:
    """Runs [a, b) of consecutive quiet frames inside [first, last)."""
    runs: List[Tuple[int, int]] = []
    start: Optional[int] = None
    for i in range(first, last):
        if values[i] <= threshold:
            if start is None:
                start = i
        elif start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, last))
    return [(a, b) for a, b in runs if b - a >= MIN_PAUSE_FRAMES]


def pause_trims(rms: List[float], frame_seconds: float = FRAME_SECONDS,
                search_seconds: float = SEARCH_SECONDS) -> Tuple[float, float]:
    """Return (trim_start, trim_end) seconds based on pauses near each edge.

    At the start the clip begins at the end of the last pause in the search
    window (just before speech); at the end it stops at the start of the first
    pause in the window (just after speech).
    """
    if len(rms) < 10:
        return 0.0, 0.0
    ordered = sorted(rms)
    median = ordered[len(ordered) // 2]
    if median <= 0:
        return 0.0, 0.0
    threshold = median * QUIET_RATIO
    window = max(1, int(round(search_seconds / frame_seconds)))
    total = len(rms)

    trim_start = 0.0
    head = _quiet_runs(rms, threshold, 0, min(window, total))
    if head:
        a, b = head[-1]
        # Leave one quiet frame before speech so the first word is not clipped.
        trim_start = max(0, b - 1) * frame_seconds

    trim_end = 0.0
    tail = _quiet_runs(rms, threshold, max(0, total - window), total)
    if tail:
        a, b = tail[0]
        cut_frame = min(total, a + 1)
        trim_end = (total - cut_frame) * frame_seconds

    duration = total * frame_seconds
    if duration - trim_start - trim_end < MIN_CLIP_AFTER_TRIM:
        return 0.0, 0.0
    return round(trim_start, 3), round(trim_end, 3)


def find_pause_trims(path: str) -> Tuple[float, float]:
    """Trims for a clip file, or (0, 0) when audio cannot be analyzed."""
    try:
        rms = read_rms_frames(path)
    except Exception as e:
        logger.warning(f"Audio pause snapping skipped: {e}")
        return 0.0, 0.0
    return pause_trims(rms)


def shift_words(words: List[dict], offset: float, duration: float) -> List[dict]:
    """Shift word timings by -offset and keep the words that still fall inside [0, duration]."""
    shifted = []
    for w in words or []:
        try:
            start = float(w.get("start", 0.0)) - offset
            end = float(w.get("end", start)) - offset
        except (TypeError, ValueError):
            continue
        if end <= 0.0 or start >= duration:
            continue
        nw = dict(w)
        nw["start"] = round(max(0.0, start), 3)
        nw["end"] = round(min(duration, max(nw["start"] + 0.05, end)), 3)
        shifted.append(nw)
    return shifted
