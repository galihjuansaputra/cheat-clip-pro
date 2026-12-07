import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.video.face_track import (
    build_track,
    cx_expression,
    find_stationary_facecam,
    ACT_MIN,
    _clear_talker,
    annotate_activity,
    follow_speaker,
    shot_keyframes,
    split_shots,
)
from backend.video.filtergraph import build_ffmpeg_filtergraph


def face(cx, cy=0.4, w=0.12, h=0.2):
    return {"cx": cx, "cy": cy, "w": w, "h": h}


def samples_from(spec, fps=4.0):
    """spec: list of (seconds, faces, cut_at_start) blocks."""
    out = []
    t = 0.0
    for seconds, faces, cut in spec:
        n = int(round(seconds * fps))
        for i in range(n):
            out.append({"t": round(t, 3), "faces": list(faces), "cut": bool(cut and i == 0 and out)})
            t += 1.0 / fps
    return out


def eval_expr(expr, t):
    """Evaluate the generated FFmpeg expression in Python (if/lt only)."""
    py = expr.replace("if(", "_if(").replace("lt(", "_lt(")
    return eval(py, {"_if": lambda c, a, b: a if c else b, "_lt": lambda a, b: a < b, "t": t})


class TestShots(unittest.TestCase):
    def test_split_on_cut_flags(self):
        s = samples_from([(2, [face(0.3)], False), (2, [face(0.7)], True)])
        shots = split_shots(s)
        self.assertEqual(len(shots), 2)
        self.assertEqual(len(shots[0]), 8)


class TestFollowSpeaker(unittest.TestCase):
    def test_sticks_to_speaker_when_small_face_appears(self):
        s = samples_from([(3, [face(0.3, w=0.15, h=0.25), face(0.8, w=0.05, h=0.08)], False)])
        targets = follow_speaker(s)
        self.assertTrue(all(abs(x - 0.3) < 1e-6 for x in targets))

    def test_switches_only_after_hold_time(self):
        a, b = face(0.3, w=0.1, h=0.15), face(0.75, w=0.2, h=0.3)
        s = samples_from([(2, [a], False), (3, [a, b], False)])
        targets = follow_speaker(s)
        # first sample with b present stays on a; ends on b
        self.assertAlmostEqual(targets[8], 0.3)
        self.assertAlmostEqual(targets[-1], 0.75)

    def test_holds_last_position_through_missed_detections(self):
        s = samples_from([(1, [face(0.4)], False), (1, [], False), (1, [face(0.41)], False)])
        targets = follow_speaker(s)
        self.assertTrue(all(abs(x - 0.4) < 0.02 for x in targets))


class TestKeyframes(unittest.TestCase):
    def test_small_jitter_is_ignored(self):
        times = [i * 0.25 for i in range(20)]
        targets = [0.5 + (0.02 if i % 2 else -0.02) for i in range(20)]
        keys = shot_keyframes(times, targets)
        self.assertEqual(len({round(k[1], 3) for k in keys}), 1)

    def test_settled_move_creates_pan(self):
        times = [i * 0.25 for i in range(24)]
        targets = [0.4] * 8 + [0.55] * 16
        keys = shot_keyframes(times, targets)
        self.assertEqual(keys[0][1], 0.4)
        self.assertAlmostEqual(keys[-1][1], 0.55)
        pan = keys[-1][0] - keys[-2][0]
        self.assertGreater(pan, 0.3)

    def test_large_move_jumps(self):
        times = [i * 0.25 for i in range(24)]
        targets = [0.25] * 8 + [0.75] * 16
        keys = shot_keyframes(times, targets)
        self.assertLess(keys[-1][0] - keys[-2][0], 0.1)


class TestBuildTrack(unittest.TestCase):
    def test_shot_cut_produces_hard_cut(self):
        s = samples_from([(3, [face(0.3)], False), (3, [face(0.7)], True)])
        track = build_track(s)
        keys = track["keyframes"]
        cut_t = 3.0
        before = [k for k in keys if k[0] < cut_t]
        self.assertAlmostEqual(before[-1][1], 0.3, places=3)
        self.assertAlmostEqual(eval_expr(cx_expression(keys), 3.1), 0.7, places=3)
        self.assertAlmostEqual(eval_expr(cx_expression(keys), 2.9), 0.3, places=3)
        self.assertEqual(track["shots"], 2)
        self.assertIsNone(track["dual"])

    def test_dual_speakers_detected(self):
        s = samples_from([(5, [face(0.2, w=0.1), face(0.8, w=0.1)], False)])
        track = build_track(s)
        self.assertIsNotNone(track["dual"])
        self.assertAlmostEqual(track["dual"]["left"]["cx"], 0.2)
        self.assertAlmostEqual(track["dual"]["right"]["cx"], 0.8)

    def test_no_faces_keeps_fallback_center(self):
        s = samples_from([(3, [], False)])
        track = build_track(s, fallback_cx=0.5)
        self.assertTrue(all(k[1] == 0.5 for k in track["keyframes"]))
        self.assertEqual(track["face_coverage"], 0.0)

    def test_follows_the_talking_face_in_a_group(self):
        quiet = [face(0.2, w=0.05, h=0.08), face(0.4, w=0.05, h=0.08)]
        talker = dict(face(0.7, w=0.04, h=0.07), act=8.0, act_n=6)
        s = samples_from([(4, quiet + [talker], False)])
        for x in s:
            for f in x["faces"]:
                if f["cx"] != 0.7:
                    f.setdefault("act", 0.5)
                    f.setdefault("act_n", 5)
        targets = follow_speaker(s)
        # The smaller but talking face wins over the biggest face from the first sample.
        self.assertTrue(all(abs(t - 0.7) < 1e-6 for t in targets))

    def test_switches_to_new_talker_only_after_hold(self):
        a = lambda act: dict(face(0.3, w=0.06, h=0.1), act=act, act_n=6)
        b = lambda act: dict(face(0.7, w=0.06, h=0.1), act=act, act_n=6)
        s = []
        for i in range(24):
            t = i / 4.0
            talking_b = i >= 8
            s.append({"t": t, "faces": [a(1.0 if talking_b else 6.0), b(6.0 if talking_b else 1.0)], "cut": False})
        targets = follow_speaker(s)
        self.assertAlmostEqual(targets[0], 0.3)
        self.assertAlmostEqual(targets[9], 0.3)    # not yet: switch needs the hold time
        self.assertAlmostEqual(targets[-1], 0.7)

    def test_unclear_activity_falls_back_to_size_rule(self):
        s = samples_from([(3, [dict(face(0.3, w=0.2, h=0.3), act=3.0, act_n=6),
                               dict(face(0.7, w=0.06, h=0.1), act=2.8, act_n=6)], False)])
        self.assertTrue(all(abs(t - 0.3) < 1e-6 for t in follow_speaker(s)))

    def test_activity_needs_several_measurements(self):
        self.assertIsNone(_clear_talker([dict(face(0.3), act=9.0, act_n=1), dict(face(0.7), act=0.1, act_n=6)]))
        self.assertIsNotNone(_clear_talker([dict(face(0.3), act=9.0, act_n=6), dict(face(0.7), act=0.1, act_n=6)]))

    def test_annotate_activity_scores_moving_mouth(self):
        import numpy as np
        rng = np.random.default_rng(0)
        still = np.zeros((12, 24), np.float32)
        samples = []
        for i in range(10):
            talking = rng.normal(0, 20, (12, 24)).astype(np.float32)
            samples.append({"t": i / 4.0, "cut": False, "faces": [
                dict(face(0.3), mouth_patch=talking, eye_patch=still.copy()),
                dict(face(0.7), mouth_patch=still.copy(), eye_patch=still.copy()),
            ]})
        annotate_activity(samples)
        last = samples[-1]["faces"]
        self.assertGreater(last[0]["act"], ACT_MIN)
        self.assertLess(last[1]["act"], 0.1)
        self.assertNotIn("mouth_patch", last[0])
        self.assertNotIn("_mp", last[0])

    def test_head_motion_is_not_talking(self):
        import numpy as np
        rng = np.random.default_rng(1)
        samples = []
        for i in range(10):
            moving = rng.normal(0, 20, (12, 24)).astype(np.float32)
            samples.append({"t": i / 4.0, "cut": False, "faces": [
                dict(face(0.3), mouth_patch=moving, eye_patch=moving.copy()),
                dict(face(0.7), mouth_patch=np.zeros((12, 24), np.float32), eye_patch=np.zeros((12, 24), np.float32)),
            ]})
        annotate_activity(samples)
        self.assertLess(samples[-1]["faces"][0]["act"], ACT_MIN)

    def test_centered_static_face_is_not_a_facecam(self):
        s = samples_from([(4, [face(0.45, 0.45, 0.1, 0.18)], False)])
        self.assertIsNone(find_stationary_facecam(s))

    def test_stationary_facecam_found(self):
        s = samples_from([(4, [face(0.85, 0.8, 0.07, 0.11), face(0.4 + 0.0, 0.5)], False)])
        cam = find_stationary_facecam(s)
        self.assertIsNotNone(cam)


class TestExpression(unittest.TestCase):
    def test_interpolates_between_keyframes(self):
        expr = cx_expression([(0.0, 0.3), (1.0, 0.3), (2.0, 0.7), (5.0, 0.7)])
        self.assertAlmostEqual(eval_expr(expr, 0.5), 0.3)
        self.assertAlmostEqual(eval_expr(expr, 1.5), 0.5)
        self.assertAlmostEqual(eval_expr(expr, 4.0), 0.7)
        self.assertAlmostEqual(eval_expr(expr, 9.0), 0.7)

    def test_single_keyframe_is_constant(self):
        self.assertEqual(cx_expression([(0.0, 0.42)]), "0.4200")


class TestFiltergraph(unittest.TestCase):
    TRACK = {"keyframes": [(0.0, 0.3), (1.0, 0.3), (1.04, 0.7), (3.0, 0.7)], "dual": None}

    def test_dynamic_crop_used_for_916(self):
        fg, _ = build_ffmpeg_filtergraph("9:16", "black", face_track=self.TRACK)
        self.assertIn("if(lt(t,", fg)

    def test_manual_crop_overrides_tracking(self):
        fg, _ = build_ffmpeg_filtergraph("9:16", "black", face_track=self.TRACK, crop_x_percent=40)
        self.assertNotIn("if(lt(t,", fg)

    def test_dynamic_crop_other_ratios(self):
        for ar in ("1:1", "4:3", "16:9", "16:9_landscape"):
            fg, _ = build_ffmpeg_filtergraph(ar, "black", face_track=self.TRACK)
            self.assertIn("if(lt(t,", fg, ar)

    def test_dual_layout_requires_dual_detection(self):
        fg, _ = build_ffmpeg_filtergraph("9:16", "black", streamer_preset="dual_face", face_track=self.TRACK)
        self.assertNotIn("vstack", fg)
        dual = {"left": face(0.2), "right": face(0.8), "share": 1.0}
        fg, _ = build_ffmpeg_filtergraph("9:16", "black", streamer_preset="dual_face",
                                         face_track={"keyframes": [], "dual": dual})
        self.assertIn("vstack", fg)

    def test_facecam_size_changes_cam_crop(self):
        fg_default, _ = build_ffmpeg_filtergraph("9:16", "black", streamer_preset="split_top_cam")
        fg_cam, _ = build_ffmpeg_filtergraph(
            "9:16", "black", streamer_preset="split_top_cam",
            face_box={"found": True, "facecam": True, "cx": 0.85, "cy": 0.8, "w": 0.07, "h": 0.1},
        )
        self.assertIn("ih*0.380", fg_default)
        self.assertIn("ih*0.280", fg_cam)


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class TestFfmpegAcceptsGraphs(unittest.TestCase):
    """Run the generated graphs through FFmpeg on a synthetic 16:9 clip."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.src = str(Path(cls.tmp) / "src.mp4")
        # Left half black, right half white: the crop position shows in the output brightness.
        subprocess.run([
            "ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi",
            "-i", "color=black:size=1280x720:rate=10,drawbox=x=640:y=0:w=640:h=720:color=white:t=fill",
            "-t", "3", "-pix_fmt", "yuv420p", cls.src,
        ], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _render(self, fg, out_map, name):
        out = str(Path(self.tmp) / name)
        res = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-i", self.src, "-filter_complex", fg,
             "-map", out_map, "-pix_fmt", "yuv420p", out],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return out

    def _mean_luma_at(self, path, t):
        res = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-ss", str(t), "-i", path, "-frames:v", "1",
             "-vf", "scale=8:8,format=gray", "-f", "rawvideo", "-"],
            capture_output=True, check=True,
        )
        data = res.stdout
        return sum(data) / max(1, len(data))

    def test_dynamic_crop_moves_from_dark_to_bright_side(self):
        track = {"keyframes": [(0.0, 0.25), (1.0, 0.25), (1.05, 0.75), (3.0, 0.75)], "dual": None}
        fg, out_map = build_ffmpeg_filtergraph("9:16", "black", face_track=track)
        out = self._render(fg, out_map, "dyn.mp4")
        self.assertLess(self._mean_luma_at(out, 0.5), 60)
        self.assertGreater(self._mean_luma_at(out, 2.0), 190)

    def test_dual_layout_renders_1080x1920(self):
        dual = {"left": face(0.25), "right": face(0.75), "share": 1.0}
        fg, out_map = build_ffmpeg_filtergraph("9:16", "black", streamer_preset="dual_face",
                                               face_track={"keyframes": [], "dual": dual})
        out = self._render(fg, out_map, "dual.mp4")
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
             "-of", "csv=p=0", out], capture_output=True, text=True, check=True,
        )
        self.assertEqual(probe.stdout.strip(), "1080,1920")


if __name__ == "__main__":
    unittest.main()
