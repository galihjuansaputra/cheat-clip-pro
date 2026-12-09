"""Audio and picture signals that tell a real moment from plain talk.

The clip picker reads the transcript, so on its own it cannot tell a calm
sentence from the same sentence shouted over laughter. This module adds
cheap, local signals and makes no AI calls:

- audio loudness every 0.5 s: loud peaks and sudden jumps in energy
- reaction tags already in the captions ([Laughter], [Applause], ...)
- scene cuts in the picture, when the video file is on disk

Each transcript line gets a short tag string (a few characters, and only on
lines where something happens) that goes into the AI prompt, and each clip
gets a small score adjustment: a bonus for real moments, a penalty and a
`flat_moment` flag for clips that are only quiet talk.

Tag letters:
    L laughter   A applause/cheering   R scream/gasp
    P loud peak  S sudden energy jump  C new shot (scene cut)
"""

import bisect
import logging
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

logger = logging.getLogger("cheat-clip-pro.scene-signals")

Line = Tuple[float, float, str]

FRAME_SECONDS = 0.5
SAMPLE_RATE = 8000
CUT_TAG_MAX_SHARE = 0.35
TAG_ORDER = "LARPSC"
MOMENT_TAGS = frozenset("LARPS")

_REACTION_TAGS = {
    "laughter": "L",
    "applause": "A",
    "cheering": "A",
    "screaming": "R",
    "gasp": "R",
}
_MOMENT_WEIGHTS = {"L": 0.45, "A": 0.35, "R": 0.3, "P": 0.3, "S": 0.25}

_PTS_RE = re.compile(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")

TAG_LEGEND = (
    "Tags in [ ] before a line's text come from the audio/picture, not the words: "
    "L=laughter, A=applause/cheering, R=scream/gasp, P=loud peak, S=sudden energy jump, C=new shot. "
    "Prefer clips whose hook or payoff contains a real moment (a tag or high interest). "
    "A clip of calm talk with no tags needs exceptionally strong words to be picked."
)


def signals_enabled() -> bool:
    return os.getenv("CHEATCLIP_SCENE_SIGNALS", "1").strip() != "0"


# ── Extraction ────────────────────────────────────────────────────────────────

def read_audio_profile(
    path: Union[str, Path],
    frame_seconds: float = FRAME_SECONDS,
    timeout: float = 600.0,
) -> List[float]:
    """RMS loudness of the audio track, one value per `frame_seconds`.

    Streams the decoded audio so a long video never sits in memory at once.
    Returns [] when the file has no audio or ffmpeg fails.
    """
    import numpy as np

    samples_per_frame = max(1, int(SAMPLE_RATE * frame_seconds))
    frame_bytes = samples_per_frame * 2
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(path),
        "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-",
    ]
    profile: List[float] = []
    proc = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + timeout
        buf = b""
        while True:
            data = proc.stdout.read(frame_bytes * 240)
            if not data:
                break
            buf += data
            usable = (len(buf) // frame_bytes) * frame_bytes
            if usable:
                pcm = np.frombuffer(buf[:usable], dtype=np.int16).astype(np.float32)
                frames = pcm.reshape(-1, samples_per_frame)
                profile.extend(np.sqrt(np.mean(frames * frames, axis=1)).tolist())
                buf = buf[usable:]
            if time.monotonic() > deadline:
                logger.warning(f"Audio profile timed out after {timeout:.0f}s; using the first {len(profile)} frames.")
                break
    except Exception as exc:
        logger.warning(f"Audio profile failed for {path}: {exc}")
        return []
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
            if proc.stdout is not None:
                proc.stdout.close()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
    return profile


def heatmap_from_profile(
    profile: Sequence[float],
    duration: float,
    frame_seconds: float = FRAME_SECONDS,
    num_points: int = 100,
) -> List[Dict[str, float]]:
    """Downsample a loudness profile into the 0-1 heatmap format the UI shows."""
    if not profile:
        return []
    if duration <= 0:
        duration = len(profile) * frame_seconds
    seg = duration / max(1, num_points)
    raw: List[float] = []
    for i in range(num_points):
        a = int((i * seg) / frame_seconds)
        b = max(a + 1, int(math.ceil(((i + 1) * seg) / frame_seconds)))
        chunk = profile[a:b]
        raw.append(math.sqrt(sum(v * v for v in chunk) / len(chunk)) if chunk else 0.0)
    lo, hi = min(raw), max(raw)
    out = []
    for i, v in enumerate(raw):
        val = 0.1 + 0.9 * ((v - lo) / (hi - lo)) if hi - lo > 1e-4 else 0.3
        out.append({
            "start_time": round(i * seg, 2),
            "end_time": round(min(duration, (i + 1) * seg), 2),
            "value": round(max(0.05, min(1.0, val)), 3),
        })
    return out


def detect_scene_cuts(
    path: Union[str, Path],
    threshold: float = 0.3,
    timeout: float = 180.0,
) -> List[float]:
    """Times (seconds) where the picture changes to a new shot.

    Only keyframes are decoded, scaled down to 160 px wide. Encoders place a
    keyframe at every hard cut, so this finds most cuts at a small fraction
    of the cost of decoding every frame.
    """
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-skip_frame", "nokey", "-i", str(path),
        "-an", "-sn", "-dn",
        "-vf", f"scale=160:-2,select='gt(scene,{threshold})',showinfo",
        "-f", "null", "-",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.warning(f"Scene cut detection timed out after {timeout:.0f}s for {path}.")
        return []
    except Exception as exc:
        logger.warning(f"Scene cut detection failed for {path}: {exc}")
        return []
    text = (res.stderr or b"").decode("utf-8", errors="ignore")
    cuts = sorted({round(float(m.group(1)), 2) for m in _PTS_RE.finditer(text)})
    return cuts


# ── Per-line annotation ───────────────────────────────────────────────────────

def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def _mean(vals: Sequence[float]) -> float:
    return sum(vals) / len(vals) if vals else 0.0


def _order_tags(tags) -> str:
    return "".join(t for t in TAG_ORDER if t in tags)


def annotate_transcript(
    lines: List[Dict[str, Any]],
    profile: Optional[Sequence[float]] = None,
    cuts: Optional[Sequence[float]] = None,
    frame_seconds: float = FRAME_SECONDS,
    set_engagement: bool = False,
) -> Dict[str, Any]:
    """Add `signals` (tag string), `moment` (0-1) and `energy_rel` to each line, in place.

    `energy_rel` is the line's loudness divided by the median line loudness
    (None without audio). With set_engagement, `engagement` is replaced by the
    line's own loudness, which is far finer than a 100-point heatmap.
    Returns which signal sources were available and how many lines got tags.
    """
    profile = list(profile or [])
    cuts = sorted(cuts or [])
    has_audio = len(profile) > 0
    has_reactions = any(line.get("reactions") for line in lines)

    energies: List[Optional[float]] = []
    for line in lines:
        if not has_audio:
            energies.append(None)
            continue
        s, e = float(line.get("start", 0.0)), float(line.get("end", 0.0))
        a = int(s / frame_seconds)
        b = max(a + 1, int(math.ceil(e / frame_seconds)))
        chunk = profile[a:b]
        energies.append(_mean(chunk) if chunk else None)

    voiced = sorted(v for v in energies if v)
    median = _percentile(voiced, 0.5)
    p10 = _percentile(voiced, 0.1)
    p90 = _percentile(voiced, 0.9)
    p95 = _percentile(voiced, 0.95)
    top = p95 if p95 > p10 else (voiced[-1] if voiced else 0.0)

    recent: List[Tuple[float, float]] = []  # (end time, energy) of the last few spoken lines
    for line, energy in zip(lines, energies):
        tags = set()
        for kind in line.get("reactions") or []:
            if kind in _REACTION_TAGS:
                tags.add(_REACTION_TAGS[kind])

        s = float(line.get("start", 0.0))
        if energy and median > 0:
            if energy >= p90 and energy >= 1.4 * median:
                tags.add("P")
            # Compare with the previous spoken lines, not the raw audio before the
            # line: a sentence after a pause is not a jump just because the pause was quiet.
            recent = [(t, v) for t, v in recent if s - t <= 15.0][-3:]
            base = _mean([v for _, v in recent])
            if base > 0 and energy >= 1.6 * base and energy >= 1.2 * median:
                tags.add("S")
            recent.append((float(line.get("end", s)), energy))
            line["energy_rel"] = round(energy / median, 2)
            if set_engagement and top > p10:
                line["engagement"] = round(max(0.05, min(1.0, 0.1 + 0.9 * (energy - p10) / (top - p10))), 3)
        else:
            line["energy_rel"] = None

        if cuts:
            i = bisect.bisect_left(cuts, s - 0.4)
            if i < len(cuts) and cuts[i] <= s + 0.8:
                tags.add("C")

        line["signals"] = _order_tags(tags)
        line["moment"] = round(min(1.0, sum(_MOMENT_WEIGHTS.get(t, 0.0) for t in tags)), 2)

    # In a fast-cut edit nearly every line starts a new shot; then "C" says
    # nothing and only costs prompt tokens, so drop it.
    if lines and sum(1 for l in lines if "C" in l["signals"]) > CUT_TAG_MAX_SHARE * len(lines):
        for l in lines:
            l["signals"] = l["signals"].replace("C", "")
    tagged = sum(1 for l in lines if l["signals"])

    return {
        "has_audio": has_audio,
        "has_reactions": has_reactions,
        "has_cuts": bool(cuts),
        "has_any": has_audio or has_reactions or bool(cuts),
        "tagged_lines": tagged,
    }


def features_for_lines(prompt_lines: Sequence[Line], enriched: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge the signals of the raw transcript lines inside each compacted prompt line."""
    mids = [(float(l.get("start", 0.0)) + float(l.get("end", 0.0))) / 2.0 for l in enriched]
    order = sorted(range(len(enriched)), key=lambda i: mids[i])
    sorted_mids = [mids[i] for i in order]

    feats: List[Dict[str, Any]] = []
    for s, e, _ in prompt_lines:
        lo = bisect.bisect_left(sorted_mids, s - 0.05)
        hi = bisect.bisect_right(sorted_mids, e + 0.05)
        members = [enriched[order[k]] for k in range(lo, hi)]
        tags = set()
        moment = 0.0
        rels = []
        for m in members:
            tags.update(m.get("signals") or "")
            moment = max(moment, float(m.get("moment") or 0.0))
            if m.get("energy_rel") is not None:
                rels.append(float(m["energy_rel"]))
        feats.append({
            "tags": _order_tags(tags),
            "moment": moment,
            "energy_rel": _mean(rels) if rels else None,
        })
    return feats


def format_prompt_line(line_no: int, line_str: str, tags: str) -> str:
    """'#N start|end[|interest] text' with '[tags] ' before the text when there are any."""
    if not tags:
        return f"#{line_no} {line_str}"
    head, _, text = line_str.partition(" ")
    return f"#{line_no} {head} [{tags}] {text}"


# ── Per-clip scoring ──────────────────────────────────────────────────────────

FLAT_ENERGY_RATIO = 0.85
FLAT_PENALTY = 10
MAX_BONUS = 10


def apply_signal_scores(
    clips: List[Dict[str, Any]],
    feats: Sequence[Dict[str, Any]],
    lines: Sequence[Line],
    summary: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Adjust virality_score by the moments inside each clip.

    - +2 per line with a moment (up to +6), +3 when one is in the first 6 s
      (the hook), +2 when one is in the last 6 s (the payoff); at most +10.
    - With audio available, a clip with no moment that is quieter than the
      video's typical speech gets -10 and the `flat_moment` flag.
    Without any signal source the clips come back unchanged. Each clip is
    scored once; `signals` holds a short summary like "L2 P1 C3".
    """
    if not summary.get("has_any") or not feats:
        return clips
    out: List[Dict[str, Any]] = []
    n = min(len(feats), len(lines))
    for clip in clips:
        c = dict(clip)
        first, last = c.get("start_line"), c.get("end_line")
        if c.get("signal_scored") or not isinstance(first, int) or not isinstance(last, int) or not (0 <= first <= last < n):
            out.append(c)
            continue

        idx = range(first, last + 1)
        clip_start, clip_end = lines[first][0], lines[last][1]
        counts: Dict[str, int] = {}
        moment_idx = []
        for i in idx:
            tags = feats[i]["tags"]
            for t in tags:
                counts[t] = counts.get(t, 0) + 1
            if any(t in MOMENT_TAGS for t in tags):
                moment_idx.append(i)

        score = int(c.get("virality_score") or 0)
        flags = list(c.get("quality_flags") or [])
        if moment_idx:
            bonus = min(6, 2 * len(moment_idx))
            if any(lines[i][0] < clip_start + 6.0 for i in moment_idx):
                bonus += 3
            if any(lines[i][1] > clip_end - 6.0 for i in moment_idx):
                bonus += 2
            score += min(MAX_BONUS, bonus)
        elif summary.get("has_audio"):
            rels = [feats[i]["energy_rel"] for i in idx if feats[i]["energy_rel"] is not None]
            if rels and _mean(rels) < FLAT_ENERGY_RATIO:
                flags.append("flat_moment")
                score -= FLAT_PENALTY

        c["virality_score"] = max(1, min(100, score))
        c["quality_flags"] = sorted(set(flags))
        c["signals"] = " ".join(f"{t}{counts[t]}" for t in TAG_ORDER if counts.get(t))
        c["signal_scored"] = True
        out.append(c)
    return out
