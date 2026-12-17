"""Follow-up LLM passes over the collected clip candidates.

1. Global rank: the windowed passes judge each part of the video on its own.
   This pass shows the model every candidate at once and lets it pick the
   strongest, most diverse set across the whole video.
2. Boundary polish: for each chosen clip the model sees a few lines before
   and after it, and may move the first/last line so the clip opens on the
   hook and ends after the payoff.

Both passes only reorder or adjust what is already there. Invalid answers
(unknown ids, line numbers outside the shown range, durations out of bounds)
are ignored, so a bad response never makes the result worse than skipping
the pass.
"""

import json
from typing import Any, Dict, List, Optional, Sequence, Tuple

Line = Tuple[float, float, str]

RANK_PROMPT = """You are the head editor making the final cut across ALL candidate clips from one video.

Pick up to {limit} clips that will perform best as standalone short-form videos, ranked strongest first.
- Prefer a clear hook in the opening line, one complete story/point, and a finished ending.
- Prefer genuine reactions, humor, tension, surprising facts, strong opinions and vivid stories over dull explanations.
- Avoid picking two clips that make the same point unless nothing better exists.
- Drop clips that open on a greeting/intro or end mid-thought.
{signal_rule}{focus_rule}{language_rule}

Answer with JSON only: {{"selected": [{{"id": <candidate id>, "score": <0-100>}}]}}

Candidates:
{candidates}
"""

POLISH_PROMPT = """You are the finishing editor checking the exact first and last transcript line of {count} short clips.

For each clip you get numbered transcript lines: [BEFORE] lines, the current [CLIP] lines, and [AFTER] lines.
Adjust `first` and `last` only when needed:
- OPENING: if the clip starts mid-sentence, on a connector ("tapi", "karena", "jadi", "but", "because", "so") or right after a 1-2 line hook/question in [BEFORE], move `first` earlier. Never pull in unrelated small talk.
- ENDING: if the clip stops on a question that [AFTER] answers, on filler ("Oke.", "So."), or right before the payoff/punchline, move `last` later until the point lands.
- Keep each clip between {min_s:.0f} and {max_s:.0f} seconds. Only use line numbers shown for that clip. If a clip is already clean, return its current first/last.

Answer with JSON only: {{"polished": [{{"id": <clip id>, "first": <line number>, "last": <line number>}}]}}

{blocks}
"""


def _line_text(lines: Sequence[Line], idx: int, limit: int = 160) -> str:
    if 0 <= idx < len(lines):
        return lines[idx][2][:limit]
    return ""


def build_rank_prompt(
    clips: List[Dict[str, Any]],
    lines: Sequence[Line],
    limit: int,
    focus: str = "",
    language_name: str = "",
) -> str:
    candidates = []
    any_signals = False
    for i, c in enumerate(clips):
        first = c.get("start_line", -1)
        last = c.get("end_line", -1)
        cand = {
            "id": i,
            "start": round(float(c.get("start_time", 0.0)), 1),
            "seconds": round(float(c.get("end_time", 0.0)) - float(c.get("start_time", 0.0)), 1),
            "score": int(c.get("virality_score") or 0),
            "title": str(c.get("title", ""))[:100],
            "opening": _line_text(lines, first if isinstance(first, int) else -1),
            "closing": _line_text(lines, last if isinstance(last, int) else -1),
            "flags": c.get("quality_flags") or [],
        }
        if c.get("signals"):
            cand["signals"] = c["signals"]
            any_signals = True
        candidates.append(cand)
    signal_rule = (
        "- `signals` counts real moments heard/seen in the clip (L laughter, A applause/cheering, "
        "R scream/gasp, P loud peak, S sudden energy jump, C new shot). Prefer clips with real "
        "moments over calm talk with none; `flat_moment` means quiet talk with no moment.\n"
        if any_signals else ""
    )
    focus_rule = f"- The user wants clips about: \"{focus}\". Prefer candidates that match it.\n" if focus else ""
    language_rule = f"- Keep any text you write in {language_name}.\n" if language_name else ""
    return RANK_PROMPT.format(
        limit=limit,
        signal_rule=signal_rule,
        focus_rule=focus_rule,
        language_rule=language_rule,
        candidates=json.dumps(candidates, ensure_ascii=False, indent=0),
    )


def apply_rank(
    clips: List[Dict[str, Any]],
    response: Optional[Dict[str, Any]],
    min_keep: int,
) -> List[Dict[str, Any]]:
    """Put the selected clips first (in the model's order, with its scores).

    Unselected clips follow in their previous order, so trimming to the
    requested count drops them first. Returns the input unchanged when the
    response is unusable or selects fewer than min_keep clips.
    """
    if not response or not isinstance(response.get("selected"), list):
        return clips
    chosen: List[int] = []
    scores: Dict[int, int] = {}
    for item in response["selected"]:
        if not isinstance(item, dict):
            continue
        try:
            cid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        if 0 <= cid < len(clips) and cid not in chosen:
            chosen.append(cid)
            try:
                scores[cid] = max(1, min(100, int(item.get("score"))))
            except (TypeError, ValueError):
                pass
    if len(chosen) < max(1, min_keep):
        return clips
    out = []
    for cid in chosen:
        c = dict(clips[cid])
        if cid in scores:
            c["virality_score"] = scores[cid]
        c["global_rank"] = len(out) + 1
        out.append(c)
    out.extend(clips[i] for i in range(len(clips)) if i not in chosen)
    return out


def build_polish_prompt(
    clips: List[Dict[str, Any]],
    lines: Sequence[Line],
    min_s: float,
    max_s: float,
    before: int = 6,
    after: int = 10,
) -> Tuple[str, Dict[int, Tuple[int, int]]]:
    """Prompt plus, per clip id, the (lowest, highest) line number it may use."""
    blocks = []
    allowed: Dict[int, Tuple[int, int]] = {}
    for i, c in enumerate(clips):
        first, last = c.get("start_line"), c.get("end_line")
        if not isinstance(first, int) or not isinstance(last, int) or not (0 <= first <= last < len(lines)):
            continue
        lo = max(0, first - before)
        hi = min(len(lines) - 1, last + after)
        allowed[i] = (lo, hi)
        rows = [f"Clip id {i} (current first={first}, last={last}):"]
        for n in range(lo, hi + 1):
            tag = "[BEFORE]" if n < first else ("[AFTER]" if n > last else "[CLIP]")
            s, e, text = lines[n]
            rows.append(f"{tag} #{n} {s:.1f}-{e:.1f}s {text}")
        blocks.append("\n".join(rows))
    prompt = POLISH_PROMPT.format(count=len(blocks), min_s=min_s, max_s=max_s, blocks="\n\n".join(blocks))
    return prompt, allowed


def apply_polish(
    clips: List[Dict[str, Any]],
    response: Optional[Dict[str, Any]],
    lines: Sequence[Line],
    allowed: Dict[int, Tuple[int, int]],
    min_s: float,
    max_s: float,
) -> List[Dict[str, Any]]:
    """Apply valid first/last changes; everything else stays as it was."""
    if not response or not isinstance(response.get("polished"), list):
        return clips
    out = [dict(c) for c in clips]
    for item in response["polished"]:
        if not isinstance(item, dict):
            continue
        try:
            cid, first, last = int(item.get("id")), int(item.get("first")), int(item.get("last"))
        except (TypeError, ValueError):
            continue
        if cid not in allowed:
            continue
        lo, hi = allowed[cid]
        if not (lo <= first <= last <= hi):
            continue
        dur = lines[last][1] - lines[first][0]
        if dur < min_s or dur > max_s:
            continue
        new_s, new_e = lines[first][0], lines[last][1]
        # Never grow a clip into another selected clip.
        overlaps = False
        for j, other in enumerate(out):
            if j == cid:
                continue
            os_, oe = float(other.get("start_time", 0.0)), float(other.get("end_time", 0.0))
            old_s, old_e = float(out[cid].get("start_time", 0.0)), float(out[cid].get("end_time", 0.0))
            was = max(0.0, min(old_e, oe) - max(old_s, os_))
            now = max(0.0, min(new_e, oe) - max(new_s, os_))
            if now > was + 0.01:
                overlaps = True
                break
        if overlaps:
            continue
        c = out[cid]
        if (first, last) == (c.get("start_line"), c.get("end_line")):
            continue
        c["start_line"], c["end_line"] = first, last
        c["start_time"] = round(lines[first][0], 2)
        c["end_time"] = round(lines[last][1], 2)
        hook = c.get("hook_time")
        if hook is None or not (c["start_time"] <= float(hook) <= c["end_time"]):
            c["hook_time"] = c["start_time"]
        c["polished"] = True
    return out
