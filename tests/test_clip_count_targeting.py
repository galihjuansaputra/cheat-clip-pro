import json
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.ai_service import (
    compute_clip_targets,
    find_uncovered_intervals,
    merge_and_deduplicate_clips,
    split_transcript_into_windows,
    synthesize_fallback_clips,
)
from backend.routers.analyze import parse_lenient_json_analysis


class TestClipCountTargeting(unittest.TestCase):
    def _make_transcript(self, total_seconds: int = 3600, step: float = 5.0):
        lines = []
        t = 0.0
        idx = 0
        while t < total_seconds:
            lines.append({
                "start": round(t, 2),
                "end": round(min(total_seconds, t + step), 2),
                "text": f"Dialogue segment number {idx} discussing interesting topic.",
                "engagement": 0.9 if idx % 20 == 0 else 0.2,
            })
            t += step
            idx += 1
        return lines

    def test_compute_clip_targets_respects_custom_36_on_long_video(self):
        res = compute_clip_targets(
            duration=3600.0,
            target_clip_count=36,
            min_target_duration=20.0,
            max_target_duration=48.0,
        )
        self.assertFalse(res["is_auto"])
        self.assertEqual(res["requested_count"], 36)
        self.assertEqual(res["effective_target"], 36)
        self.assertIsNone(res["feasibility_note"])
        self.assertGreaterEqual(res["max_clips"], 36)

    def test_compute_clip_targets_caps_short_video_feasibility(self):
        # 600s video with min 40s/clip can hold at most 15 non-overlapping clips
        res = compute_clip_targets(
            duration=600.0,
            target_clip_count=36,
            min_target_duration=40.0,
            max_target_duration=85.0,
        )
        self.assertEqual(res["effective_target"], 15)
        self.assertIsNotNone(res["feasibility_note"])

    def test_split_transcript_into_windows_distributes_36_clips(self):
        compacted = [f"{i * 5.0:.1f}|{(i + 1) * 5.0:.1f} Segment {i} text" for i in range(720)]
        windows = split_transcript_into_windows(
            compacted,
            start_bound=0.0,
            end_bound=3600.0,
            desired_count=36,
            max_clips_per_call=8,
            max_lines_per_call=450,
        )
        self.assertGreaterEqual(len(windows), 5)
        self.assertEqual(sum(w["target_clips"] for w in windows), 36)
        # Ensure tail of video is not dropped
        self.assertAlmostEqual(windows[-1]["end_time"], 3600.0, delta=5.0)

    def test_synthesize_fallback_clips_produces_36_not_5(self):
        transcript = self._make_transcript(total_seconds=3600, step=5.0)
        clips = synthesize_fallback_clips(
            enriched_transcript=transcript,
            desired_count=36,
            start_bound=0.0,
            end_bound=3600.0,
            duration_pref="30s",
            min_target_duration=20.0,
            max_target_duration=48.0,
            lang_code="id",
        )
        self.assertEqual(len(clips), 36)
        # Verify non-overlapping and sorted
        for i in range(1, len(clips)):
            self.assertGreaterEqual(clips[i]["start_time"], clips[i - 1]["end_time"] - 1.5)

    def test_synthesize_fallback_clips_fills_deficit_without_overlapping_ai_clips(self):
        transcript = self._make_transcript(total_seconds=1800, step=5.0)
        existing = [
            {"start_time": 100.0, "end_time": 135.0, "virality_score": 95, "title": "AI Clip 1"},
            {"start_time": 500.0, "end_time": 535.0, "virality_score": 92, "title": "AI Clip 2"},
        ]
        fillers = synthesize_fallback_clips(
            enriched_transcript=transcript,
            desired_count=10,
            start_bound=0.0,
            end_bound=1800.0,
            duration_pref="30s",
            min_target_duration=20.0,
            max_target_duration=48.0,
            lang_code="en",
            existing_clips=existing,
        )
        self.assertEqual(len(fillers), 10)
        merged = merge_and_deduplicate_clips(existing + fillers)
        self.assertEqual(len(merged), 12)

    def test_find_uncovered_intervals(self):
        clips = [
            {"start_time": 10.0, "end_time": 40.0},
            {"start_time": 100.0, "end_time": 140.0},
        ]
        gaps = find_uncovered_intervals(clips, 0.0, 200.0, min_gap=20.0)
        self.assertEqual(gaps, [(40.0, 100.0), (140.0, 200.0)])

    def test_lenient_parser_recovers_truncated_json_clips(self):
        truncated = json.dumps({
            "summary": "Video summary",
            "clips": [
                {"title": "Clip One", "start_time": 10.0, "end_time": 40.0, "virality_score": 90},
                {"title": "Clip Two", "start_time": 50.0, "end_time": 80.0, "virality_score": 85},
            ],
        })[:-10]  # simulate mid-stream truncation
        parsed = parse_lenient_json_analysis(truncated, "Host", "en")
        self.assertIsNotNone(parsed)
        self.assertGreaterEqual(len(parsed["clips"]), 1)


if __name__ == "__main__":
    unittest.main()
