import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.clip_boundaries import (
    apply_boundary_guards,
    has_hanging_end,
    has_weak_start,
    is_intro_greeting,
    is_punctuated,
    order_by_quality,
    parse_compacted_lines,
    refine_line_bounds,
    resolve_line_indices,
)
from backend.routers.analyze import parse_lenient_json_analysis


def _lines(texts, step=5.0, start=60.0):
    """Build compacted transcript lines 'start|end text' of `step` seconds each."""
    out = []
    t = start
    for text in texts:
        out.append(f"{t:.1f}|{t + step:.1f} {text}")
        t += step
    return parse_compacted_lines(out)


class TestLanguageGuards(unittest.TestCase):
    def test_hanging_end_detects_connectors_and_commas(self):
        self.assertTrue(has_hanging_end("Ini penting banget karena"))
        self.assertTrue(has_hanging_end("and the reason is,"))
        self.assertTrue(has_hanging_end("We went there and"))
        self.assertFalse(has_hanging_end("Itu alasannya."))
        self.assertFalse(has_hanging_end("That is the answer"))

    def test_weak_start(self):
        self.assertTrue(has_weak_start("Tapi ternyata dia tahu."))
        self.assertTrue(has_weak_start("because nobody checked"))
        self.assertFalse(has_weak_start("Ternyata dia tahu."))

    def test_intro_greeting_only_near_video_start(self):
        self.assertTrue(is_intro_greeting("Halo semuanya, kembali lagi di channel ini", 3.0))
        self.assertTrue(is_intro_greeting("Hey guys, welcome back to the channel", 10.0))
        self.assertFalse(is_intro_greeting("Halo semuanya, kembali lagi di channel ini", 300.0))
        self.assertFalse(is_intro_greeting("Ternyata modalnya cuma sejuta.", 5.0))

    def test_punctuation_detection(self):
        self.assertTrue(is_punctuated(_lines(["Satu.", "Dua.", "tiga"])))
        self.assertFalse(is_punctuated(_lines(["satu dua", "tiga empat", "lima enam"])))


class TestResolveLineIndices(unittest.TestCase):
    def setUp(self):
        self.lines = _lines([f"Kalimat nomor {i}." for i in range(20)], step=5.0, start=0.0)

    def test_uses_line_numbers_when_consistent_with_times(self):
        clip = {"start_line": 4, "end_line": 9, "start_time": 20.0, "end_time": 50.0}
        self.assertEqual(resolve_line_indices(clip, self.lines), (4, 9))

    def test_uses_line_numbers_when_times_missing(self):
        clip = {"start_line": 2, "end_line": 6, "start_time": 0.0, "end_time": 0.0}
        self.assertEqual(resolve_line_indices(clip, self.lines), (2, 6))

    def test_falls_back_to_times_when_line_numbers_disagree(self):
        clip = {"start_line": 15, "end_line": 19, "start_time": 20.0, "end_time": 50.0}
        self.assertEqual(resolve_line_indices(clip, self.lines), (4, 9))

    def test_falls_back_to_times_when_line_numbers_invalid(self):
        clip = {"start_line": -1, "end_line": 99, "start_time": 21.0, "end_time": 44.0}
        self.assertEqual(resolve_line_indices(clip, self.lines), (4, 8))

    def test_returns_none_without_any_bounds(self):
        self.assertIsNone(resolve_line_indices({"start_line": -1, "end_line": -1}, self.lines))


class TestRefineLineBounds(unittest.TestCase):
    def test_extends_end_past_hanging_connector(self):
        lines = _lines([
            "Ada satu hal yang orang jarang tahu.",
            "Modal awalnya cuma sejuta.",
            "Dan dia hampir bangkrut karena",
            "supplier pertamanya kabur bawa uang.",
            "Topik lain dimulai di sini.",
        ])
        first, last = refine_line_bounds(0, 2, lines, min_duration=10.0, max_duration=40.0)
        self.assertEqual((first, last), (0, 3))

    def test_pulls_start_back_from_weak_opening(self):
        lines = _lines([
            "Ini cerita soal investor pertamanya.",
            "Dia sempat ditolak sepuluh kali,",
            "tapi akhirnya dapat pendanaan besar.",
            "Itu titik baliknya.",
        ])
        first, last = refine_line_bounds(2, 3, lines, min_duration=5.0, max_duration=40.0)
        self.assertEqual(first, 1)
        self.assertEqual(last, 3)

    def test_extends_question_until_answer(self):
        lines = _lines([
            "Kenapa banyak bisnis gagal di tahun pertama?",
            "Jawabannya sederhana, cashflow.",
            "Pembahasan berikutnya.",
        ])
        first, last = refine_line_bounds(0, 0, lines, min_duration=5.0, max_duration=40.0)
        self.assertEqual(last, 1)

    def test_never_exceeds_max_duration(self):
        lines = _lines(["Mulai cerita dan", "lalu dan", "terus dan", "lagi dan", "selesai."], step=10.0)
        first, last = refine_line_bounds(0, 0, lines, min_duration=5.0, max_duration=25.0)
        self.assertLessEqual(lines[last][1] - lines[first][0], 25.0)

    def test_reaches_minimum_duration(self):
        lines = _lines([f"Kalimat {i}." for i in range(10)], step=5.0)
        first, last = refine_line_bounds(3, 3, lines, min_duration=20.0, max_duration=60.0)
        self.assertGreaterEqual(lines[last][1] - lines[first][0], 20.0)

    def test_unpunctuated_captions_do_not_extend_every_clip(self):
        lines = _lines([
            "ini cerita yang seru banget",
            "dia akhirnya menang turnamen",
            "habis itu pindah topik",
            "topik lain lagi",
        ])
        first, last = refine_line_bounds(0, 1, lines, min_duration=5.0, max_duration=60.0)
        self.assertEqual((first, last), (0, 1))


class TestApplyBoundaryGuards(unittest.TestCase):
    def setUp(self):
        self.lines = _lines([
            "Halo semuanya, kembali lagi di channel ini.",
            "Hari ini kita bahas bisnis kopi.",
            "Ternyata modal awalnya cuma sejuta.",
            "Dia hampir bangkrut karena",
            "supplier pertamanya kabur.",
            "Tapi dia bangkit lagi dalam setahun.",
            "Sekarang punya dua puluh cabang.",
        ], step=6.0, start=0.0)

    def test_line_numbers_become_timestamps_and_boundaries_are_fixed(self):
        clip = {"start_line": 2, "end_line": 3, "start_time": 0, "end_time": 0, "virality_score": 80}
        [out] = apply_boundary_guards([clip], self.lines, min_duration=10.0, max_duration=40.0)
        self.assertEqual(out["start_time"], 12.0)
        self.assertGreaterEqual(out["end_line"], 4)
        self.assertEqual(out["end_time"], self.lines[out["end_line"]][1])
        self.assertEqual(out["quality_flags"], [])
        self.assertEqual(out["virality_score"], 80)

    def test_intro_and_incomplete_clips_are_penalized_and_ordered_last(self):
        intro = {"start_line": 0, "end_line": 2, "start_time": 0, "end_time": 0, "virality_score": 90}
        incomplete = {"start_line": 5, "end_line": 6, "start_time": 0, "end_time": 0,
                      "virality_score": 85, "story_complete": False}
        good = {"start_line": 2, "end_line": 4, "start_time": 0, "end_time": 0, "virality_score": 70}
        guarded = apply_boundary_guards([intro, incomplete, good], self.lines, 10.0, 40.0)
        by_line = {c["start_line"]: c for c in guarded}
        self.assertIn("intro_greeting", by_line[0]["quality_flags"])
        self.assertEqual(by_line[0]["virality_score"], 65)
        self.assertIn("story_incomplete", by_line[guarded[1]["start_line"]]["quality_flags"])
        ordered = order_by_quality(guarded)
        self.assertEqual(ordered[0]["virality_score"], 70)
        self.assertEqual(ordered[0]["quality_flags"], [])

    def test_hook_time_stays_inside_clip(self):
        clip = {"start_line": 2, "end_line": 4, "start_time": 0, "end_time": 0,
                "hook_time": 999.0, "virality_score": 50}
        [out] = apply_boundary_guards([clip], self.lines, 10.0, 40.0)
        self.assertTrue(out["start_time"] <= out["hook_time"] <= out["end_time"])

    def test_respects_search_range_bounds(self):
        clip = {"start_line": 2, "end_line": 4, "start_time": 0, "end_time": 0, "virality_score": 50}
        [out] = apply_boundary_guards([clip], self.lines, 10.0, 40.0, start_bound=14.0, end_bound=27.0)
        self.assertGreaterEqual(out["start_time"], 14.0)
        self.assertLessEqual(out["end_time"], 27.0)


class TestLenientParserCarriesQualityFields(unittest.TestCase):
    def test_json_with_line_numbers(self):
        raw = (
            '{"summary": "s", "clips": [{"title": "Judul", "start_line": 3, "end_line": 7, '
            '"start_time": 15.0, "end_time": 40.0, "virality_score": 88, '
            '"standalone": false, "story_complete": true}]}'
        )
        parsed = parse_lenient_json_analysis(raw, "Host", "id")
        clip = parsed["clips"][0]
        self.assertEqual((clip["start_line"], clip["end_line"]), (3, 7))
        self.assertFalse(clip["standalone"])
        self.assertTrue(clip["story_complete"])

    def test_missing_fields_default_to_unknown_line_and_passing_flags(self):
        raw = '{"summary": "s", "clips": [{"title": "T", "start_time": 1.0, "end_time": 30.0}]}'
        clip = parse_lenient_json_analysis(raw, "", "en")["clips"][0]
        self.assertEqual((clip["start_line"], clip["end_line"]), (-1, -1))
        self.assertTrue(clip["standalone"])
        self.assertTrue(clip["story_complete"])

    def test_regex_recovery_reads_line_numbers(self):
        raw = '{"summary": "s", "clips": [{"title": "T" "start_line": 4, "end_line": 9, "standalone": false}'
        parsed = parse_lenient_json_analysis(raw, "", "en")
        clip = parsed["clips"][0]
        self.assertEqual((clip["start_line"], clip["end_line"]), (4, 9))
        self.assertFalse(clip["standalone"])


if __name__ == "__main__":
    unittest.main()
