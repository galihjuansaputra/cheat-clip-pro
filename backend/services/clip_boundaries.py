"""Deterministic clip boundary guards for AI-selected clips.

The AI picks clips by transcript line number. This module turns those line
numbers into timestamps and then checks the opening and closing lines with
simple Indonesian/English language rules, so a clip does not open on a
dangling connector ("tapi", "because") or stop right before the payoff.
"""

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

Line = Tuple[float, float, str]

_SENTENCE_END = (".", "!", "?", "…", "。", "！", "？")

# Words that leave a thought open when they are the last word of a clip.
HANGING_END_WORDS = frozenset({
    # Indonesian
    "dan", "atau", "tapi", "tetapi", "namun", "karena", "karna", "soalnya", "jadi",
    "makanya", "terus", "trus", "lalu", "kemudian", "kalau", "kalo", "jika", "yang",
    "dengan", "untuk", "buat", "dari", "ke", "di", "pada", "bahwa", "supaya", "agar",
    "sehingga", "seperti", "kayak", "kaya", "ketika", "saat", "waktu", "pas", "padahal",
    "sedangkan", "adalah", "yaitu", "yakni", "tentang", "soal", "sampai", "sampe",
    "hingga", "walaupun", "meskipun", "biar", "si", "sang", "para", "nah", "gini", "begini",
    # English
    "and", "or", "but", "so", "because", "that", "which", "who", "where", "when", "if",
    "then", "with", "for", "from", "to", "in", "on", "at", "of", "the", "a", "an",
    "like", "about", "into", "while", "although", "though", "whether", "than", "is", "are",
})

# Words that mean the clip starts in the middle of an ongoing thought.
WEAK_START_WORDS = frozenset({
    "dan", "atau", "tapi", "tetapi", "namun", "karena", "karna", "soalnya", "jadi",
    "makanya", "terus", "trus", "lalu", "sehingga", "padahal", "sedangkan", "yang",
    "juga", "itu", "nya", "tersebut",
    "and", "or", "but", "so", "because", "which", "then", "also", "anyway",
})

# Short filler lines that only set up what comes next ("Oke.", "Jadi gini.").
_SHORT_SETUP_RE = re.compile(
    r"^(oke+|ok|okay|nah|jadi|jadi gini|gini|begini|sebentar|semenit|tunggu|"
    r"so|well|alright|right|anyway|wait|listen|look)[\s.,!…]*$",
    re.IGNORECASE,
)

# Channel intros and greetings that rarely work as a short-form opening.
_INTRO_RE = re.compile(
    r"\b(welcome back|welcome to (my|the|our) channel|what'?s up (guys|everyone)|"
    r"hey (guys|everyone)|hi (guys|everyone)|don'?t forget to (like|subscribe)|"
    r"smash (that|the) like|subscribe|halo (semua|semuanya|teman|guys|gaes)|"
    r"hai (semua|semuanya|guys|gaes)|assalamu'?alaikum|selamat datang|"
    r"kembali lagi (di|bersama)|jangan lupa (like|subscribe|share)|"
    r"hari ini kita (akan )?(bahas|ngobrol|membahas))\b",
    re.IGNORECASE,
)

_WORD_RE = re.compile(r"[A-Za-zÀ-ɏ0-9']+")

INTRO_WINDOW_SECONDS = 45.0


def _words(text: str) -> List[str]:
    return [w.lower() for w in _WORD_RE.findall(text or "")]


def ends_sentence(text: str) -> bool:
    stripped = (text or "").rstrip(" \"'”’)]")
    return stripped.endswith(_SENTENCE_END)


def is_question_end(text: str) -> bool:
    stripped = (text or "").rstrip(" \"'”’)]")
    return stripped.endswith(("?", "？"))


def has_hanging_end(text: str) -> bool:
    """True when the text stops on a connector, or stops with a comma or dash."""
    stripped = (text or "").rstrip(" \"'”’)]")
    if not stripped:
        return False
    if stripped.endswith((",", ";", ":", "-", "—", "–")):
        return True
    words = _words(stripped)
    return bool(words) and words[-1] in HANGING_END_WORDS


def has_weak_start(text: str) -> bool:
    words = _words(text)
    return bool(words) and words[0] in WEAK_START_WORDS


def is_short_setup(text: str) -> bool:
    return bool(_SHORT_SETUP_RE.match((text or "").strip()))


def is_intro_greeting(text: str, start_time: float) -> bool:
    """True for a channel greeting or intro near the start of the video."""
    return float(start_time) < INTRO_WINDOW_SECONDS and bool(_INTRO_RE.search(text or ""))


def is_punctuated(lines: Sequence[Line], threshold: float = 0.3) -> bool:
    """True when enough lines end a sentence for punctuation to be meaningful."""
    if not lines:
        return False
    ended = sum(1 for _, _, text in lines if ends_sentence(text))
    return ended / len(lines) >= threshold


def parse_compacted_lines(compacted_lines: Sequence[str]) -> List[Line]:
    """Parse 'start|end[|eng] text' transcript lines into (start, end, text) tuples."""
    parsed: List[Line] = []
    for raw in compacted_lines:
        head, _, text = str(raw).partition(" ")
        parts = head.split("|")
        try:
            start = float(parts[0])
            end = float(parts[1]) if len(parts) > 1 else start
        except (ValueError, IndexError):
            continue
        parsed.append((start, max(start, end), text.strip()))
    return parsed


def _to_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _index_at_time(lines: Sequence[Line], t: float, prefer: str) -> int:
    """Index of the line containing time t, or the nearest line on the preferred side.

    A time on the border of two lines belongs to the line it starts (for a
    clip start) or ends (for a clip end).
    """
    for i, (s, e, _) in enumerate(lines):
        if prefer == "start" and s - 0.05 <= t < e - 0.05:
            return i
        if prefer == "end" and s + 0.05 < t <= e + 0.05:
            return i
    for i, (s, e, _) in enumerate(lines):
        if s - 0.05 <= t <= e + 0.05:
            return i
    if prefer == "start":
        later = [i for i, (s, _, _) in enumerate(lines) if s >= t]
        return later[0] if later else len(lines) - 1
    earlier = [i for i, (_, e, _) in enumerate(lines) if e <= t]
    return earlier[-1] if earlier else 0


def resolve_line_indices(clip: Dict[str, Any], lines: Sequence[Line]) -> Optional[Tuple[int, int]]:
    """Pick (first, last) line indices for a clip, preferring the AI's line numbers.

    Line numbers are used only when both are valid and agree roughly with the
    clip's timestamps (or the timestamps are missing). Otherwise the
    timestamps are mapped onto the lines.
    """
    if not lines:
        return None
    n = len(lines)
    start_time = float(clip.get("start_time") or 0.0)
    end_time = float(clip.get("end_time") or 0.0)
    has_times = end_time > start_time

    first = _to_int(clip.get("start_line"))
    last = _to_int(clip.get("end_line"))
    if first is not None and last is not None and 0 <= first <= last < n:
        if not has_times:
            return first, last
        line_start, line_end = lines[first][0], lines[last][1]
        overlap = max(0.0, min(end_time, line_end) - max(start_time, line_start))
        span = max(0.1, min(end_time - start_time, line_end - line_start))
        if overlap / span >= 0.5:
            return first, last

    if not has_times:
        return None
    first = _index_at_time(lines, start_time, "start")
    last = _index_at_time(lines, end_time, "end")
    if last < first:
        last = first
    return first, last


def refine_line_bounds(
    first: int,
    last: int,
    lines: Sequence[Line],
    min_duration: float,
    max_duration: float,
    max_pull_back: int = 2,
    max_extend: int = 3,
) -> Tuple[int, int]:
    """Move the clip's first/last line so it opens and closes on a complete thought.

    The clip never grows past max_duration, so a fix that would make it too
    long is skipped.
    """
    n = len(lines)
    if n == 0:
        return first, last
    first = max(0, min(first, n - 1))
    last = max(first, min(last, n - 1))

    def dur(a: int, b: int) -> float:
        return lines[b][1] - lines[a][0]

    # Auto-generated captions often have no punctuation at all; a missing
    # full stop only means "unfinished" when the transcript uses punctuation.
    punctuated = is_punctuated(lines)

    # Opening: pull in the line before when the clip starts mid-thought.
    pulled = 0
    while first > 0 and pulled < max_pull_back:
        prev_text = lines[first - 1][2]
        cur_text = lines[first][2]
        starts_mid_thought = has_weak_start(cur_text) or has_hanging_end(prev_text)
        if not starts_mid_thought or (ends_sentence(prev_text) and not has_weak_start(cur_text)):
            break
        if dur(first - 1, last) > max_duration:
            break
        first -= 1
        pulled += 1

    # Closing: extend while the last line leaves the thought open.
    extended = 0
    while last < n - 1 and extended < max_extend:
        text = lines[last][2]
        next_text = lines[last + 1][2]
        open_end = (
            has_hanging_end(text)
            or is_question_end(text)
            or is_short_setup(text)
            or (punctuated and not ends_sentence(text))
            or has_weak_start(next_text)
        )
        if not open_end:
            break
        if dur(first, last + 1) > max_duration:
            break
        last += 1
        extended += 1

    # Reach the minimum duration by adding whole lines, the end first.
    while dur(first, last) < min_duration:
        if last < n - 1 and dur(first, last + 1) <= max_duration:
            last += 1
        elif first > 0 and dur(first - 1, last) <= max_duration:
            first -= 1
        else:
            break

    # Do not end on a dangling connector if dropping one line keeps the minimum.
    while last > first and has_hanging_end(lines[last][2]) and dur(first, last - 1) >= min_duration:
        if punctuated and not ends_sentence(lines[last - 1][2]):
            break
        if has_hanging_end(lines[last - 1][2]):
            break
        last -= 1

    return first, last


def apply_boundary_guards(
    clips: List[Dict[str, Any]],
    lines: Sequence[Line],
    min_duration: float,
    max_duration: float,
    start_bound: float = 0.0,
    end_bound: float = 0.0,
) -> List[Dict[str, Any]]:
    """Return copies of clips with refined start/end times and quality penalties.

    Penalties lower virality_score so weaker clips rank last:
    - not standalone or story not complete (as judged by the AI): -20 each
    - opening on a channel greeting/intro: -25
    Each clip gets a `quality_flags` list naming the reasons.
    """
    result: List[Dict[str, Any]] = []
    for clip in clips:
        c = dict(clip)
        flags: List[str] = list(c.get("quality_flags") or [])
        indices = resolve_line_indices(c, lines)
        if indices is not None:
            first, last = refine_line_bounds(indices[0], indices[1], lines, min_duration, max_duration)
            start = lines[first][0]
            end = lines[last][1]
            if start_bound > 0:
                start = max(start_bound, start)
            if end_bound > 0:
                end = min(end_bound, end)
            if end > start:
                c["start_time"] = round(start, 2)
                c["end_time"] = round(end, 2)
                c["start_line"] = first
                c["end_line"] = last
                hook = c.get("hook_time")
                if hook is None or not (c["start_time"] <= float(hook) <= c["end_time"]):
                    c["hook_time"] = c["start_time"]
                opening = lines[first][2]
                if is_intro_greeting(opening, start):
                    flags.append("intro_greeting")

        score = int(c.get("virality_score") or 0)
        if c.get("standalone") is False:
            flags.append("not_standalone")
            score -= 20
        if c.get("story_complete") is False:
            flags.append("story_incomplete")
            score -= 20
        if "intro_greeting" in flags:
            score -= 25
        c["virality_score"] = max(1, min(100, score))
        c["quality_flags"] = sorted(set(flags))
        result.append(c)
    return result


def order_by_quality(clips: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Sort clips so ones without quality flags come first, each group by score."""
    return sorted(
        clips,
        key=lambda c: (bool(c.get("quality_flags")), -int(c.get("virality_score") or 0)),
    )
