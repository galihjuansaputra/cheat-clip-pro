import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.video import audio_snap
from backend.video.audio_snap import pause_trims, shift_words
from backend.services import render_cache
from backend.services import render_service
from backend.schemas.render import RenderSettingsModel
import backend.video_engine as engine

HAS_FFMPEG = bool(shutil.which("ffmpeg"))


class TestPauseTrims(unittest.TestCase):
    def test_trims_into_pauses_near_edges(self):
        # 20 ms frames: word tail (5 frames), pause (6), speech, pause (5), next word (4)
        rms = [800] * 5 + [10] * 6 + [1000] * 200 + [10] * 5 + [900] * 4
        start, end = pause_trims(rms)
        self.assertAlmostEqual(start, 0.20, places=2)   # after the pause, 1 frame before speech
        self.assertAlmostEqual(end, 0.16, places=2)     # drop next word + most of the pause

    def test_short_dip_inside_word_is_not_a_pause(self):
        rms = [900] * 3 + [10, 10] + [900] * 200
        self.assertEqual(pause_trims(rms), (0.0, 0.0))

    def test_continuous_speech_is_left_alone(self):
        self.assertEqual(pause_trims([700] * 300), (0.0, 0.0))

    def test_never_trims_clip_below_minimum(self):
        rms = [10] * 10 + [900] * 100 + [10] * 10  # 2.4 s clip
        self.assertEqual(pause_trims(rms), (0.0, 0.0))

    def test_shift_words(self):
        words = [{"word": "a", "start": 0.1, "end": 0.2}, {"word": "b", "start": 0.5, "end": 0.9},
                 {"word": "c", "start": 9.8, "end": 10.4}]
        out = shift_words(words, 0.3, 9.6)
        self.assertEqual([w["word"] for w in out], ["b", "c"])
        self.assertAlmostEqual(out[0]["start"], 0.2)
        self.assertLessEqual(out[-1]["end"], 9.6)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
class TestPauseTrimsOnRealAudio(unittest.TestCase):
    def test_detects_pauses_in_generated_audio(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.wav")
            # tone 0-0.12s, silence 0.12-0.3s, tone 0.3-5.8s, silence 5.8-5.95s, tone to 6.0s
            expr = "if(lt(t,0.12),1,if(lt(t,0.3),0,if(lt(t,5.8),1,if(lt(t,5.95),0,1))))*0.5*sin(2*PI*300*t)"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                            f"aevalsrc='{expr}':s=8000:d=6", path], check=True)
            start, end = audio_snap.find_pause_trims(path)
            self.assertTrue(0.2 <= start <= 0.3, start)
            self.assertTrue(0.04 <= end <= 0.2, end)


class TestRenderCache(unittest.TestCase):
    CLIP = {"start_time": 10.0, "end_time": 40.0, "title": "T"}

    def test_key_changes_with_settings_range_and_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            bgm = os.path.join(tmp, "m.mp3")
            Path(bgm).write_bytes(b"x")
            settings = {"aspect_ratio": "9:16", "bgm_file_path": bgm}
            k1 = render_cache.render_cache_key("u", self.CLIP, settings, [], 1)
            self.assertEqual(k1, render_cache.render_cache_key("u", dict(self.CLIP), dict(settings), [], 1))
            self.assertNotEqual(k1, render_cache.render_cache_key("u", self.CLIP, {**settings, "aspect_ratio": "1:1"}, [], 1))
            self.assertNotEqual(k1, render_cache.render_cache_key("u", {**self.CLIP, "end_time": 41.0}, settings, [], 1))
            Path(bgm).write_bytes(b"longer music file")
            self.assertNotEqual(k1, render_cache.render_cache_key("u", self.CLIP, settings, [], 1))


    def test_engine_code_change_invalidates_key(self):
        k1 = render_cache.render_cache_key("u", self.CLIP, {}, [], 1)
        with mock.patch.object(render_cache, "_engine_fingerprint", "different-code"):
            self.assertNotEqual(k1, render_cache.render_cache_key("u", self.CLIP, {}, [], 1))
        self.assertTrue(render_cache.engine_fingerprint())
    def test_transcript_outside_clip_does_not_change_key(self):
        t1 = [{"start": 12.0, "end": 14.0, "text": "inside"}]
        t2 = t1 + [{"start": 300.0, "end": 302.0, "text": "far away"}]
        self.assertEqual(
            render_cache.render_cache_key("u", self.CLIP, {}, t1, 1),
            render_cache.render_cache_key("u", self.CLIP, {}, t2, 1),
        )

    def test_store_lookup_materialize(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / "c"
            out = os.path.join(tmp, "out.mp4")
            Path(out).write_bytes(b"video")
            render_cache.store(cache_dir, "k", out)
            self.assertEqual(render_cache.lookup(cache_dir, "k", lambda p: True), out)
            copy = os.path.join(tmp, "copy.mp4")
            render_cache.materialize(out, copy)
            self.assertEqual(Path(copy).read_bytes(), b"video")
            os.unlink(out)
            self.assertIsNone(render_cache.lookup(cache_dir, "k", lambda p: True))
            self.assertFalse((cache_dir / "k.json").exists())


class TestEncoderFallback(unittest.TestCase):
    def tearDown(self):
        engine._BROKEN_HW_ENCODERS.clear()

    def test_hw_error_detection(self):
        self.assertTrue(engine.is_hw_encoder_error("[h264_nvenc] OpenEncodeSessionEx failed: no capable devices"))
        self.assertFalse(engine.is_hw_encoder_error("moov atom not found"))

    def test_broken_encoder_is_swapped_for_cpu(self):
        name, args = engine.ENCODER_CONFIGS["nvenc"]
        self.assertEqual(engine.usable_encoder(name, args)[0], "h264_nvenc")
        engine.mark_hw_encoder_broken("h264_nvenc")
        self.assertEqual(engine.usable_encoder(name, args)[0], "libx264")
        engine.mark_hw_encoder_broken("libx264")
        self.assertNotIn("libx264", engine._BROKEN_HW_ENCODERS)

    def test_bitrate_caps(self):
        for key in ("nvenc", "qsv"):
            self.assertIn("-maxrate", engine.ENCODER_CONFIGS[key][1])


class TestConcurrency(unittest.TestCase):
    def test_concurrency_per_encoder(self):
        s = RenderSettingsModel()
        cases = {"h264_nvenc": 2, "h264_qsv": 2, "h264_amf": 1}
        for codec, expected in cases.items():
            with mock.patch.object(engine, "resolve_encoder", return_value=(codec, [])):
                self.assertEqual(render_service.batch_concurrency(s), expected, codec)
        with mock.patch.object(engine, "resolve_encoder", return_value=("libx264", [])), \
                mock.patch("os.cpu_count", return_value=16):
            self.assertEqual(render_service.batch_concurrency(s), 3)
        with mock.patch.dict(os.environ, {"CHEATCLIP_RENDER_CONCURRENCY": "5"}):
            self.assertEqual(render_service.batch_concurrency(s), 5)

    def test_clips_render_in_parallel_up_to_limit(self):
        batch_id = "test_parallel_batch"
        render_service.RENDER_BATCHES[batch_id] = {"clips": [{} for _ in range(5)], "current_clip_index": 0}
        active = 0
        peak = 0
        done = []

        async def fake_render(**kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            done.append(kwargs["idx"])

        try:
            with mock.patch.object(render_service, "render_single_batch_clip", side_effect=fake_render), \
                    mock.patch.object(render_service, "batch_concurrency", return_value=2):
                started = time.time()
                asyncio.run(render_service.render_clips_concurrently(
                    batch_id, [0, 1, 2, 3, 4], [{}] * 5, RenderSettingsModel(), "u", None, None))
                elapsed = time.time() - started
            self.assertEqual(sorted(done), [0, 1, 2, 3, 4])
            self.assertEqual(peak, 2)
            self.assertLess(elapsed, 0.24)  # 3 waves of 0.05 s, not 5
            self.assertEqual(render_service.RENDER_BATCHES[batch_id]["current_clip_index"], 4)
        finally:
            render_service.RENDER_BATCHES.pop(batch_id, None)

    def test_cancel_kills_every_process_of_batch(self):
        batch_id = "test_cancel_many"
        p1, p2 = mock.Mock(pid=111), mock.Mock(pid=222)
        p1.poll.return_value = None
        p2.poll.return_value = None
        render_service.register_batch_process(batch_id, p1)
        render_service.register_batch_process(batch_id, p2)
        render_service.unregister_batch_process(batch_id)  # both still running: kept
        self.assertEqual(len(render_service.ACTIVE_BATCH_PROCESSES[batch_id]), 2)
        with mock.patch.object(render_service, "kill_process_tree") as kill, \
                mock.patch.object(render_service, "save_render_batches"):
            render_service.cancel_batch_rendering(batch_id)
        self.assertEqual(sorted(c.args[0] for c in kill.call_args_list), [111, 222])
        self.assertNotIn(batch_id, render_service.ACTIVE_BATCH_PROCESSES)
        render_service.CANCELLED_BATCH_IDS.discard(batch_id)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg not installed")
class TestTrimmedRender(unittest.TestCase):
    def test_source_offset_and_duration_trim_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src.mp4")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=25",
                            "-f", "lavfi", "-i", "sine=frequency=300", "-t", "6", "-shortest",
                            "-c:v", "libx264", "-c:a", "aac", "-pix_fmt", "yuv420p", src], check=True)
            out = os.path.join(tmp, "out.mp4")
            with mock.patch("backend.video.face_track.analyze_clip", return_value=None):
                engine.render_clip_to_mp4(
                    src, out, aspect_ratio="9:16", enable_face_tracking=False,
                    clip_duration=5.2, hardware_accel="cpu",
                    source_offset=0.3, source_duration=5.2,
                )
            dur = float(subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", out],
                capture_output=True, text=True, check=True).stdout.strip())
            self.assertAlmostEqual(dur, 5.2, delta=0.15)


if __name__ == "__main__":
    unittest.main()
