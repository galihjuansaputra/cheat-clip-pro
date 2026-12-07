"""Parse YouTube json3 caption tracks into lines with word timings and reaction tags.

json3 auto-captions carry a start time per word (`tStartMs` of the event plus
`tOffsetMs` of each segment), repeat the previous line in "rolling" events,
and mark sounds like `[Laughter]` or `[Musik]`. The old parser joined each
event's text and dropped all of that. This keeps word timings for fast,
Whisper-free subtitles, removes rolling duplicates, and records reaction tags
as a separate signal before cleaning them out of the text.
"""

import html
import re
from typing import Any, Dict, List, Optional, Tuple

_REACTION_RE = re.compile(r"\[([^\]]{2,40})\]|\(([^)]{2,40})\)")
_REACTION_KINDS = {
    "laughter": ("laugh", "tertawa", "ketawa", "tawa"),
    "applause": ("applause", "tepuk tangan", "clapping"),
    "cheering": ("cheer", "sorak"),
    "screaming": ("scream", "teriak", "jerit"),
    "gasp": ("gasp", "kaget"),
    "music": ("music", "musik", "lagu"),
}
_CENSOR_RE = re.compile(r"\[\s*_+\s*\]")
_SPACE_RE = re.compile(r"\s+")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")


def reaction_kind(tag: str) -> Optional[str]:
    low = tag.lower()
    for kind, needles in _REACTION_KINDS.items():
        if any(n in low for n in needles):
            return kind
    return None


def extract_reactions(text: str) -> Tuple[str, List[str]]:
    """Return (clean text, reaction kinds found) for a caption line."""
    kinds: List[str] = []

    def repl(m: "re.Match[str]") -> str:
        tag = m.group(1) or m.group(2) or ""
        kind = reaction_kind(tag)
        if kind:
            kinds.append(kind)
            return " "
        return m.group(0)

    cleaned = _CENSOR_RE.sub(" ", text or "")
    cleaned = _REACTION_RE.sub(repl, cleaned)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", _SPACE_RE.sub(" ", cleaned)).strip()
    return cleaned, kinds


def _event_words(ev: Dict[str, Any], spread_multi: bool = False) -> List[Dict[str, Any]]:
    """Words of one event with absolute start times (seconds).

    Auto-captions time each word (one token per segment, with tOffsetMs).
    Manual captions put a whole line in one segment; those events return []
    rather than invented word times. In an auto-caption document
    (`spread_multi`), the odd segment that holds several tokens gets its tokens
    spread evenly until the next segment, instead of dropping the whole line.
    """
    base = float(ev.get("tStartMs", 0) or 0) / 1000.0
    ev_end = base + float(ev.get("dDurationMs", 0) or 0) / 1000.0
    segs = []
    for seg in ev.get("segs") or []:
        tokens = html.unescape(str(seg.get("utf8", ""))).split()
        if tokens:
            segs.append((base + float(seg.get("tOffsetMs", 0) or 0) / 1000.0, tokens))
    words = []
    for i, (start, tokens) in enumerate(segs):
        if len(tokens) == 1:
            words.append({"word": tokens[0], "start": round(start, 3)})
            continue
        if not spread_multi:
            return []
        nxt = segs[i + 1][0] if i + 1 < len(segs) else max(ev_end, start + 0.25 * len(tokens))
        step = max(0.05, (nxt - start) / len(tokens))
        for k, tok in enumerate(tokens):
            words.append({"word": tok, "start": round(start + k * step, 3)})
    return words


def _is_auto_caption_doc(events: List[Dict[str, Any]]) -> bool:
    """Auto-captions split almost every word into its own segment; manual ones do not."""
    single = multi = 0
    for ev in events:
        for seg in ev.get("segs") or []:
            n = len(html.unescape(str(seg.get("utf8", ""))).split())
            if n == 1:
                single += 1
            elif n > 1:
                multi += 1
    return single >= 20 and single >= 4 * multi


def parse_json3(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Turn a json3 caption document into transcript lines.

    Each line: {text, start, duration, words: [{word, start, end}], reactions: [kind]}.
    Word end times run to the next word's start (or the line end).
    """
    events = [ev for ev in (data or {}).get("events") or [] if ev.get("segs")]
    lines: List[Dict[str, Any]] = []
    prev_text = ""
    auto_doc = _is_auto_caption_doc(events)
    for ev in events:
        text_raw = html.unescape("".join(str(s.get("utf8", "")) for s in ev.get("segs") or []))
        if not text_raw.strip():
            continue
        start = float(ev.get("tStartMs", 0) or 0) / 1000.0
        dur = float(ev.get("dDurationMs", 0) or 0) / 1000.0
        text, reactions = extract_reactions(text_raw.replace("\n", " "))
        if prev_text and text.startswith(prev_text) and lines:
            text = text[len(prev_text):].strip()
        if not text and not reactions:
            continue
        words = []
        for w in _event_words(ev, spread_multi=auto_doc):
            clean, w_reactions = extract_reactions(w["word"])
            if clean and not w_reactions:
                words.append({"word": clean, "start": w["start"]})
        end = start + max(0.1, dur)
        for i, w in enumerate(words):
            nxt = words[i + 1]["start"] if i + 1 < len(words) else end
            w["end"] = round(max(w["start"] + 0.05, min(nxt, end)), 3)
        line = {
            "text": text,
            "start": round(start, 3),
            "duration": round(max(0.1, dur), 3),
        }
        if words:
            line["words"] = words
        if reactions:
            line["reactions"] = sorted(set(reactions))
        lines.append(line)
        prev_text = text

    # Clamp overlaps so each line ends where the next begins.
    for a, b in zip(lines, lines[1:]):
        if a["start"] + a["duration"] > b["start"]:
            a["duration"] = round(max(0.1, b["start"] - a["start"]), 3)
            for w in a.get("words") or []:
                w["end"] = round(min(w["end"], b["start"]), 3)
    return [ln for ln in lines if ln["text"]]


def words_for_range(lines: List[Dict[str, Any]], start: float, end: float) -> List[Dict[str, Any]]:
    """Words inside [start, end] relative to `start`.

    Returns [] unless every transcript line overlapping the range has word
    timings, so a clip is never subtitled with gaps; callers then fall back to
    Whisper.
    """
    out: List[Dict[str, Any]] = []
    overlapping = 0
    for line in lines or []:
        try:
            ls = float(line.get("start", 0.0))
            le = float(line["end"]) if "end" in line else ls + float(line.get("duration", 0.0))
        except (TypeError, ValueError):
            continue
        if le <= start or ls >= end or not str(line.get("text", "")).strip():
            continue
        overlapping += 1
        if not line.get("words"):
            return []
        for w in line.get("words") or []:
            try:
                ws, we = float(w["start"]), float(w.get("end", w["start"]))
            except (KeyError, TypeError, ValueError):
                continue
            if we <= start or ws >= end:
                continue
            out.append({
                "word": str(w.get("word", "")),
                "start": round(max(0.0, ws - start), 3),
                "end": round(min(end, we) - start, 3),
            })
    return out if overlapping else []
