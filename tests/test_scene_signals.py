import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.services.clip_boundaries import parse_compacted_lines
from backend.services.clip_passes import build_rank_prompt
from backend.services.scene_signals import (
    annotate_transcript,
    apply_signal_scores,
    detect_scene_cuts,
    features_for_lines,
    format_prompt_line,
    heatmap_from_profile,
    read_audio_profile,
)


def _transcript(n=20, step=5.0):
    return [{"start": i * step, "end": (i + 1) * step, "text": f"line {i}."} for i in range(n)]


def _profile(n_lines=20, step=5.0, loud=(), quiet=(), fs=0.5):
    """Loudness 100 everywhere, 400 inside `loud` lines, 50 inside `quiet` lines."""
    frames_per_line = int(step / fs)
    out = []
    for i in range(n_lines):
        v = 400.0 if i in loud else (50.0 if i in quiet else 100.0)
        out.extend([v] * frames_per_line)
    return out


class AnnotateTests(unittest.TestCase):
    def test_reactions_become_tags(self):
        lines = _transcript(4)
        lines[1]["reactions"] = ["laughter"]
        lines[2]["reactions"] = ["applause", "music"]
        summary = annotate_transcript(lines)
        self.assertEqual(lines[1]["signals"], "L")
        self.assertEqual(lines[2]["signals"], "A")
        self.assertEqual(lines[0]["signals"], "")
        self.assertTrue(summary["has_reactions"])
        self.assertFalse(summary["has_audio"])
        self.assertGreater(lines[1]["moment"], 0)

    def test_loud_line_gets_peak_and_jump(self):
        lines = _transcript()
        annotate_transcript(lines, profile=_profile(loud={10}))
        self.assertIn("P", lines[10]["signals"])
        self.assertIn("S", lines[10]["signals"])
        self.assertEqual(lines[5]["signals"], "")
        self.assertAlmostEqual(lines[5]["energy_rel"], 1.0)

    def test_speech_after_silence_is_not_a_jump(self):
        lines = _transcript(6)
        # Line 2 is silent; line 3 is normal speech and must not count as a sudden jump.
        lines.pop(2)
        prof = _profile(6, quiet=set())
        prof[20:30] = [1.0] * 10
        annotate_transcript(lines, profile=prof)
        self.assertNotIn("S", lines[2]["signals"])

    def test_scene_cut_marks_line_start(self):
        lines = _transcript(20)
        annotate_transcript(lines, cuts=[15.2])
        self.assertEqual(lines[3]["signals"], "C")
        self.assertEqual(lines[4]["signals"], "")

    def test_cut_tag_dropped_when_every_line_has_one(self):
        lines = _transcript(10)
        annotate_transcript(lines, cuts=[i * 5.0 for i in range(10)])
        self.assertTrue(all(l["signals"] == "" for l in lines))

    def test_engagement_replaced_only_when_asked(self):
        lines = _transcript()
        for l in lines:
            l["engagement"] = 0.5
        annotate_transcript(lines, profile=_profile(loud={3}))
        self.assertEqual(lines[3]["engagement"], 0.5)
        annotate_transcript(lines, profile=_profile(loud={3}), set_engagement=True)
        self.assertGreater(lines[3]["engagement"], lines[4]["engagement"])


class PromptTests(unittest.TestCase):
    def test_tags_go_before_text(self):
        self.assertEqual(format_prompt_line(4, "10.0|15.0|0.80 Hello there.", "LP"), "#4 10.0|15.0|0.80 [LP] Hello there.")
        self.assertEqual(format_prompt_line(4, "10.0|15.0 Hello.", ""), "#4 10.0|15.0 Hello.")

    def test_features_merge_raw_lines_into_compacted_lines(self):
        raw = _transcript(4)
        raw[1]["reactions"] = ["laughter"]
        annotate_transcript(raw)
        compact = parse_compacted_lines(["0.0|10.0 line 0. line 1.", "10.0|20.0 line 2. line 3."])
        feats = features_for_lines(compact, raw)
        self.assertEqual(feats[0]["tags"], "L")
        self.assertEqual(feats[1]["tags"], "")


class ScoringTests(unittest.TestCase):
    def _setup(self, loud=(), quiet=(), reactions=None):
        raw = _transcript()
        for idx, kinds in (reactions or {}).items():
            raw[idx]["reactions"] = kinds
        prof = _profile(loud=set(loud), quiet=set(quiet)) if (loud or quiet) else None
        summary = annotate_transcript(raw, profile=prof)
        lines = [(l["start"], l["end"], l["text"]) for l in raw]
        return features_for_lines(lines, raw), lines, summary

    def test_moment_in_hook_gets_bonus(self):
        feats, lines, summary = self._setup(loud={10})
        clip = {"start_line": 10, "end_line": 15, "virality_score": 70}
        out = apply_signal_scores([clip], feats, lines, summary)[0]
        self.assertEqual(out["virality_score"], 75)  # +2 one moment line, +3 in hook
        self.assertEqual(out["signals"], "P1 S1")
        self.assertNotIn("flat_moment", out["quality_flags"])

    def test_quiet_clip_without_moment_is_flagged(self):
        feats, lines, summary = self._setup(loud={1}, quiet={10, 11, 12, 13, 14, 15})
        clip = {"start_line": 10, "end_line": 15, "virality_score": 70}
        out = apply_signal_scores([clip], feats, lines, summary)[0]
        self.assertEqual(out["virality_score"], 60)
        self.assertIn("flat_moment", out["quality_flags"])

    def test_reactions_only_never_penalize(self):
        feats, lines, summary = self._setup(reactions={2: ["laughter"]})
        clip = {"start_line": 10, "end_line": 15, "virality_score": 70}
        out = apply_signal_scores([clip], feats, lines, summary)[0]
        self.assertEqual(out["virality_score"], 70)
        self.assertEqual(out["quality_flags"], [])

    def test_scored_once(self):
        feats, lines, summary = self._setup(loud={1}, quiet={10, 11, 12, 13, 14, 15})
        clip = {"start_line": 10, "end_line": 15, "virality_score": 70}
        once = apply_signal_scores([clip], feats, lines, summary)
        twice = apply_signal_scores(once, feats, lines, summary)
        self.assertEqual(twice[0]["virality_score"], 60)

    def test_no_signals_leaves_clips_alone(self):
        clip = {"start_line": 0, "end_line": 3, "virality_score": 70}
        self.assertEqual(apply_signal_scores([clip], [], [], {"has_any": False}), [clip])

    def test_rank_prompt_shows_signals_only_when_present(self):
        lines = [(0.0, 5.0, "a."), (5.0, 10.0, "b.")]
        plain = build_rank_prompt([{"start_line": 0, "end_line": 1}], lines, 1)
        self.assertNotIn("signals", plain)
        tagged = build_rank_prompt([{"start_line": 0, "end_line": 1, "signals": "L1"}], lines, 1)
        self.assertIn('"signals": "L1"', tagged)
        self.assertIn("real moments", tagged)


class HeatmapTests(unittest.TestCase):
    def test_heatmap_from_profile_normalizes(self):
        prof = [100.0] * 20 + [400.0] * 20
        hm = heatmap_from_profile(prof, 20.0, num_points=2)
        self.assertEqual([p["value"] for p in hm], [0.1, 1.0])
        self.assertEqual(hm[1]["start_time"], 10.0)

    def test_empty_profile(self):
        self.assertEqual(heatmap_from_profile([], 10.0), [])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class FfmpegTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.video = str(Path(cls.tmp) / "cuts.mp4")
        subprocess.run([
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=red:s=320x240:d=4,format=yuv420p",
            "-f", "lavfi", "-i", "color=blue:s=320x240:d=4,format=yuv420p",
            "-f", "lavfi", "-i", "sine=f=440:d=8,volume='if(between(t,5,6),1,0.05)':eval=frame",
            "-filter_complex", "[0][1]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-map", "2", "-c:v", "libx264", "-g", "250", "-c:a", "aac", cls.video,
        ], check=True, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_detects_cut(self):
        cuts = detect_scene_cuts(self.video)
        self.assertTrue(any(abs(c - 4.0) < 0.2 for c in cuts), cuts)

    def test_audio_profile_finds_loud_part(self):
        prof = read_audio_profile(self.video)
        self.assertGreaterEqual(len(prof), 15)
        loudest = max(range(len(prof)), key=lambda i: prof[i])
        self.assertTrue(10 <= loudest <= 12, loudest)

    def test_missing_file(self):
        self.assertEqual(read_audio_profile(str(Path(self.tmp) / "nope.mp4")), [])
        self.assertEqual(detect_scene_cuts(str(Path(self.tmp) / "nope.mp4")), [])


if __name__ == "__main__":
    unittest.main()
