import logging
import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple, Union

from google import genai

from backend.config import logger

KNOWN_FLASH_MODELS = [
    'gemini-2.0-flash',
    'gemini-2.0-flash-lite',
    'gemini-1.5-flash',
    'gemini-1.5-flash-8b',
]


def parse_gemini_model_sort_key(name: str):
    """Sort key for Gemini models: parses major and minor versions (e.g. 3.7, 3.6, 3.5, 2.5, 2.0, 1.5),
    tier (standard > lite/8b > preview/exp), so newest and most capable models come first."""
    name_clean = (name or "").split('/')[-1].lower()
    m = re.search(r'(\d+)(?:\.(\d+))?', name_clean)
    if m:
        major = int(m.group(1))
        minor = int(m.group(2)) if m.group(2) is not None else 0
    else:
        major, minor = 0, 0

    if 'lite' in name_clean or '8b' in name_clean:
        tier = 2
    elif 'exp' in name_clean or 'preview' in name_clean:
        tier = 1
    else:
        tier = 3

    return (major, minor, tier, name_clean)


def get_flash_models_for_key(client: genai.Client) -> List[str]:
    """Dynamically query all available flash models for the given API key.
    Discovers newer versions (e.g., 3.7, 3.6, 3.5) and earlier versions (2.5, 2.0, 1.5),
    merging with known fallback models and sorting in descending order of version/capability."""
    discovered = []
    try:
        models_page = client.models.list()
        for m in models_page:
            name = m.name or ""
            short_name = name.split('/')[-1]
            if "gemini" in short_name.lower() and "flash" in short_name.lower():
                if m.supported_actions and "generateContent" not in m.supported_actions:
                    continue
                # Exclude non-text, specialized, or non-generative tasks
                exclude_keywords = [
                    'tuning', 'thinking', 'vision', 'image', 'tts',
                    'omni', 'customtools', 'embed', 'realtime', 'robotics'
                ]
                if not any(x in short_name.lower() for x in exclude_keywords):
                    if short_name not in discovered:
                        discovered.append(short_name)
    except Exception as e:
        logger.warning(f"Could not dynamically list models: {e}")

    # Combine discovered with known flash models, preserving uniqueness
    combined_pool = list(dict.fromkeys(discovered + KNOWN_FLASH_MODELS))
    # Sort descending so newest versions (e.g. 2.5, 2.0, 1.5) are prioritized
    ordered = sorted(combined_pool, key=parse_gemini_model_sort_key, reverse=True)
    # Cap to top 4 distinct models to prevent excessive fallback cycles
    return ordered[:4]


def list_available_gemini_models(api_key: str = "") -> List[str]:
    """Fetches list of available Gemini models using the user's API key, prioritizing Flash models (newest first)."""
    default_models = [
        'gemini-2.0-flash',
        'gemini-2.0-flash-lite',
        'gemini-1.5-flash',
        'gemini-1.5-flash-8b',
        'gemini-2.0-pro-exp-02-05'
    ]
    key_to_use = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
    if not key_to_use or key_to_use.lower() == "mock":
        return default_models
    try:
        client = genai.Client(api_key=key_to_use)
        models_page = client.models.list()
        
        flash_models = []
        pro_models = []
        other_models = []
        
        for m in models_page:
            name = m.name or ""
            if "gemini" in name.lower():
                if m.supported_actions and "generateContent" not in m.supported_actions:
                    continue
                
                short_name = name.split('/')[-1]
                exclude_keywords = [
                    'tuning', 'thinking', 'vision', 'image', 'tts',
                    'omni', 'customtools', 'embed', 'realtime', 'robotics'
                ]
                if any(x in short_name.lower() for x in exclude_keywords):
                    continue
                
                if "flash" in short_name.lower():
                    if short_name not in flash_models:
                        flash_models.append(short_name)
                elif "pro" in short_name.lower():
                    if short_name not in pro_models:
                        pro_models.append(short_name)
                elif any(x in short_name.lower() for x in ['lite', 'exp']):
                    if short_name not in other_models:
                        other_models.append(short_name)
        
        # Sort flash models by version descending (e.g. 3.7, 3.6, 3.5, 2.5, 2.0, 1.5)
        ordered_flash = sorted(
            list(dict.fromkeys(flash_models + KNOWN_FLASH_MODELS)),
            key=parse_gemini_model_sort_key,
            reverse=True
        )
        ordered_pro = sorted(pro_models, key=parse_gemini_model_sort_key, reverse=True)
        ordered_other = sorted(other_models, key=parse_gemini_model_sort_key, reverse=True)
        
        final_list = ordered_flash + ordered_pro + ordered_other
        if not final_list:
            final_list = default_models
            
        return final_list
    except Exception as e:
        logger.error(f"Error listing models: {e}")
        return default_models


def compute_clip_targets(
    duration: float,
    target_clip_count: Optional[Union[int, str]],
    min_target_duration: float,
    max_target_duration: float,
) -> Dict[str, Any]:
    """Computes effective clip count targets, ranges, and physical duration feasibility."""
    is_auto = False
    requested_count: Optional[int] = None

    if target_clip_count is not None:
        if isinstance(target_clip_count, str) and target_clip_count.strip().lower() == "auto":
            is_auto = True
        else:
            try:
                parsed = int(target_clip_count)
                if parsed <= 0:
                    is_auto = True
                else:
                    requested_count = parsed
            except (ValueError, TypeError):
                is_auto = True
    else:
        is_auto = True

    safe_min_dur = max(8.0, float(min_target_duration or 18.0))
    max_feasible = max(1, int(duration // safe_min_dur)) if duration > 0 else 50

    if not is_auto and requested_count is not None:
        effective_target = min(requested_count, max_feasible) if duration > 0 else requested_count
        feasibility_note = None
        if duration > 0 and requested_count > max_feasible:
            feasibility_note = (
                f"Requested {requested_count} clips, capped to {effective_target} non-overlapping clips "
                f"for {int(duration)}s duration (min {int(safe_min_dur)}s/clip)."
            )

        if effective_target <= 5:
            min_clips = max(1, effective_target - 1)
            max_clips = effective_target + 2
        elif effective_target <= 10:
            min_clips = max(1, effective_target - 2)
            max_clips = effective_target + 3
        else:
            min_clips = max(1, effective_target - 3)
            max_clips = effective_target + 4

        return {
            "is_auto": False,
            "requested_count": requested_count,
            "effective_target": effective_target,
            "min_clips": min_clips,
            "max_clips": max_clips,
            "max_feasible": max_feasible,
            "feasibility_note": feasibility_note,
            "clip_range_label": f"{min_clips}-{max_clips}",
            "auto_clip_target": None,
        }

    if duration <= 300:
        auto_range, desired = "3-5", 4
        min_c, max_c = 3, 5
    elif duration <= 900:
        auto_range, desired = "5-10", 8
        min_c, max_c = 5, 10
    elif duration <= 1800:
        auto_range, desired = "8-15", 12
        min_c, max_c = 8, 15
    elif duration <= 3600:
        auto_range, desired = "10-20", 15
        min_c, max_c = 10, 20
    else:
        auto_range, desired = "15-25", 20
        min_c, max_c = 15, 25

    effective_target = min(desired, max_feasible) if duration > 0 else desired
    return {
        "is_auto": True,
        "requested_count": None,
        "effective_target": effective_target,
        "min_clips": min(min_c, effective_target),
        "max_clips": max(max_c, effective_target),
        "max_feasible": max_feasible,
        "feasibility_note": None,
        "clip_range_label": f"{auto_range} clips (AI-selected based on viral potential)",
        "auto_clip_target": auto_range,
    }


def _parse_compacted_line_bounds(line: str) -> Tuple[float, float]:
    """Extracts (start, end) floats from a compacted transcript line formatted as 'start|end[|eng] text'."""
    head = line.split(" ", 1)[0]
    parts = head.split("|")
    try:
        s = float(parts[0])
        e = float(parts[1]) if len(parts) > 1 else s
        return s, max(s, e)
    except (ValueError, IndexError):
        return 0.0, 0.0


def split_transcript_into_windows(
    compacted_lines: List[str],
    start_bound: float,
    end_bound: float,
    desired_count: int,
    max_clips_per_call: int = 8,
    max_lines_per_call: int = 450,
) -> List[Dict[str, Any]]:
    """Splits compacted transcript lines into contiguous timeline windows with proportional clip quotas."""
    if not compacted_lines:
        return []

    total_lines = len(compacted_lines)
    k_by_clips = math.ceil(max(1, desired_count) / max(1, max_clips_per_call))
    k_by_lines = math.ceil(total_lines / max(1, max_lines_per_call))
    num_windows = max(1, k_by_clips, k_by_lines)
    num_windows = min(num_windows, total_lines, 10)

    if num_windows <= 1:
        first_s, _ = _parse_compacted_line_bounds(compacted_lines[0])
        _, last_e = _parse_compacted_line_bounds(compacted_lines[-1])
        return [{
            "window_index": 0,
            "total_windows": 1,
            "lines": compacted_lines,
            "start_time": max(start_bound, first_s),
            "end_time": min(end_bound, last_e) if end_bound > 0 else last_e,
            "target_clips": max(1, desired_count),
        }]

    base_size = total_lines // num_windows
    rem_lines = total_lines % num_windows

    windows: List[Dict[str, Any]] = []
    cursor = 0
    for idx in range(num_windows):
        chunk_len = base_size + (1 if idx < rem_lines else 0)
        chunk_lines = compacted_lines[cursor:cursor + chunk_len]
        cursor += chunk_len
        if not chunk_lines:
            continue
        w_start, _ = _parse_compacted_line_bounds(chunk_lines[0])
        _, w_end = _parse_compacted_line_bounds(chunk_lines[-1])
        windows.append({
            "window_index": len(windows),
            "total_windows": num_windows,
            "lines": chunk_lines,
            "start_time": w_start,
            "end_time": max(w_start, w_end),
            "target_clips": 1,
        })

    # Distribute desired_count proportionally by window line count
    actual_windows = len(windows)
    if actual_windows > 0:
        total_allocated = 0
        for w in windows:
            share = max(1, int(round((len(w["lines"]) / total_lines) * desired_count)))
            w["target_clips"] = share
            total_allocated += share

        # Adjust rounding difference so sum(target_clips) == desired_count
        diff = desired_count - total_allocated
        i = 0
        while diff != 0 and actual_windows > 0:
            w = windows[i % actual_windows]
            if diff > 0:
                w["target_clips"] += 1
                diff -= 1
            elif diff < 0 and w["target_clips"] > 1:
                w["target_clips"] -= 1
                diff += 1
            else:
                if all(win["target_clips"] <= 1 for win in windows):
                    break
            i += 1

        for idx, w in enumerate(windows):
            w["window_index"] = idx
            w["total_windows"] = actual_windows

    return windows


def merge_and_deduplicate_clips(
    clips: List[Dict[str, Any]],
    min_iou: float = 0.45,
    overlap_ratio: float = 0.5,
) -> List[Dict[str, Any]]:
    """Merges clip lists and removes overlapping duplicates, keeping higher virality_score."""
    if not clips:
        return []

    sorted_candidates = sorted(
        clips,
        key=lambda c: (int(c.get("virality_score") or 0), -float(c.get("start_time") or 0.0)),
        reverse=True,
    )

    kept: List[Dict[str, Any]] = []
    for cand in sorted_candidates:
        s1 = float(cand.get("start_time") or 0.0)
        e1 = float(cand.get("end_time") or 0.0)
        if e1 <= s1:
            continue

        is_dup = False
        for existing in kept:
            s2 = float(existing.get("start_time") or 0.0)
            e2 = float(existing.get("end_time") or 0.0)
            overlap = max(0.0, min(e1, e2) - max(s1, s2))
            if overlap <= 0.0:
                continue
            min_dur = max(0.1, min(e1 - s1, e2 - s2))
            union = max(0.1, (e1 - s1) + (e2 - s2) - overlap)
            if (overlap / min_dur) >= overlap_ratio or (overlap / union) >= min_iou:
                is_dup = True
                break

        if not is_dup:
            kept.append(cand)

    return kept


def find_uncovered_intervals(
    clips: List[Dict[str, Any]],
    start_bound: float,
    end_bound: float,
    min_gap: float = 15.0,
) -> List[Tuple[float, float]]:
    """Finds contiguous time intervals within [start_bound, end_bound] not covered by existing clips."""
    if end_bound <= start_bound:
        return []

    intervals = []
    for c in clips or []:
        s = max(start_bound, float(c.get("start_time") or 0.0))
        e = min(end_bound, float(c.get("end_time") or 0.0))
        if e > s:
            intervals.append((s, e))

    if not intervals:
        return [(start_bound, end_bound)] if (end_bound - start_bound) >= min_gap else []

    intervals.sort(key=lambda x: x[0])
    merged: List[Tuple[float, float]] = [intervals[0]]
    for s, e in intervals[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + 1.0:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))

    gaps: List[Tuple[float, float]] = []
    cursor = start_bound
    for s, e in merged:
        if (s - cursor) >= min_gap:
            gaps.append((round(cursor, 2), round(s, 2)))
        cursor = max(cursor, e)

    if (end_bound - cursor) >= min_gap:
        gaps.append((round(cursor, 2), round(end_bound, 2)))

    return gaps


def _target_clip_length(duration_pref: str, index: int) -> float:
    if duration_pref == "15s":
        return 15.0
    if duration_pref == "60s":
        return 60.0
    if duration_pref == "auto":
        auto_lens = [25.0, 45.0, 75.0, 35.0, 60.0, 85.0, 22.0, 50.0]
        return auto_lens[index % len(auto_lens)]
    return 30.0


def synthesize_fallback_clips(
    enriched_transcript: List[Dict[str, Any]],
    desired_count: int,
    start_bound: float,
    end_bound: float,
    duration_pref: str,
    min_target_duration: float,
    max_target_duration: float,
    lang_code: str = "en",
    existing_clips: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Synthesizes up to desired_count non-overlapping clips from heatmap peaks and uncovered dialogue intervals."""
    if not enriched_transcript or desired_count <= 0 or end_bound <= start_bound:
        return []

    existing = list(existing_clips or [])
    occupied: List[Tuple[float, float]] = [
        (float(c.get("start_time") or 0.0), float(c.get("end_time") or 0.0))
        for c in existing
        if float(c.get("end_time") or 0.0) > float(c.get("start_time") or 0.0)
    ]

    def _overlaps_occupied(s: float, e: float) -> bool:
        for os_t, oe_t in occupied:
            if max(s, os_t) < min(e, oe_t) - 1.0:
                return True
        return False

    def _snap_end(st: float, ideal_len: float, max_end_limit: float) -> float:
        raw_end = min(max_end_limit, st + min(max_target_duration, ideal_len))
        if raw_end - st < min_target_duration:
            raw_end = min(max_end_limit, st + min_target_duration)
        best_end = raw_end
        best_diff = float("inf")
        for l in enriched_transcript:
            le = float(l.get("end", 0.0))
            if st + min_target_duration <= le <= min(max_end_limit, st + max_target_duration):
                diff = abs(le - raw_end)
                if diff < best_diff:
                    best_diff = diff
                    best_end = le
        return round(best_end, 2)

    selected_ranges: List[Tuple[float, float]] = []

    # Phase A: Prioritize genuine heatmap/audio peaks (engagement > 0)
    # A line's `moment` (laughter, loud peak, ... from scene_signals) counts on top of its engagement.
    def _line_interest(l: Dict[str, Any]) -> float:
        return float(l.get("engagement") or 0.0) + 0.5 * float(l.get("moment") or 0.0)

    has_peaks = any(_line_interest(l) > 0.0 for l in enriched_transcript)
    if has_peaks:
        sorted_lines = sorted(enriched_transcript, key=_line_interest, reverse=True)
        for l in sorted_lines:
            if len(selected_ranges) >= desired_count:
                break
            st = max(start_bound, float(l.get("start", 0.0)))
            ideal_len = _target_clip_length(duration_pref, len(selected_ranges))
            et = _snap_end(st, ideal_len, end_bound)
            if (et - st) < min_target_duration:
                continue
            if not _overlaps_occupied(st, et):
                selected_ranges.append((st, et))
                occupied.append((st, et))

    # Phase B: Fill remaining deficit evenly across uncovered dialogue intervals
    if len(selected_ranges) < desired_count:
        all_current = existing + [{"start_time": s, "end_time": e} for s, e in selected_ranges]
        gaps = find_uncovered_intervals(all_current, start_bound, end_bound, min_gap=min_target_duration)
        for g_start, g_end in gaps:
            if len(selected_ranges) >= desired_count:
                break
            cursor = g_start
            while cursor + min_target_duration <= g_end and len(selected_ranges) < desired_count:
                # Snap cursor to first transcript line inside or near [cursor, g_end]
                snapped_start = cursor
                for l in enriched_transcript:
                    ls = float(l.get("start", 0.0))
                    if cursor - 1.5 <= ls <= g_end - min_target_duration:
                        snapped_start = max(g_start, ls)
                        break

                ideal_len = _target_clip_length(duration_pref, len(selected_ranges))
                et = _snap_end(snapped_start, ideal_len, g_end)
                if (et - snapped_start) >= min_target_duration and not _overlaps_occupied(snapped_start, et):
                    selected_ranges.append((snapped_start, et))
                    occupied.append((snapped_start, et))
                    cursor = et + 0.5
                else:
                    cursor += min_target_duration

    selected_ranges.sort(key=lambda r: r[0])

    generated: List[Dict[str, Any]] = []
    for i, (st, et) in enumerate(selected_ranges):
        seg_lines = [l["text"] for l in enriched_transcript if max(l["start"], st) < min(l["end"], et)]
        seg_text = " ".join(seg_lines).strip()
        preview = seg_text[:60] + "..." if len(seg_text) > 60 else (seg_text or f"Viral Highlight #{i + 1}")
        score = max(65, min(95, int(94 - (i * 25 / max(1, len(selected_ranges))))))

        if lang_code == "id":
            generated.append({
                "title": f"Momen Menarik #{i + 1}",
                "start_time": round(st, 2),
                "end_time": round(et, 2),
                "hook_time": round(st, 2),
                "virality_score": score,
                "key_quotes": [seg_text[:80]] if seg_text else [],
                "title_suggestion": f"Cuplikan Pilihan #{i + 1}",
                "caption_suggestion": f"Momen terbaik dari video: {preview} #viral #trending",
                "hashtag_suggestion": "#viral #shorts #trending",
            })
        else:
            generated.append({
                "title": f"Key Highlight #{i + 1}",
                "start_time": round(st, 2),
                "end_time": round(et, 2),
                "hook_time": round(st, 2),
                "virality_score": score,
                "key_quotes": [seg_text[:80]] if seg_text else [],
                "title_suggestion": f"Must Watch Moment #{i + 1}",
                "caption_suggestion": f"Key highlight from video: {preview} #viral #trending",
                "hashtag_suggestion": "#viral #shorts #trending",
            })

    return generated
