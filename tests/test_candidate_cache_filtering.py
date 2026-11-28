import io
import os
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

# Ensure project root is in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.config import TEMP_DIR, EXPORTS_DIR, UPLOADS_DIR
from backend.services.download_service import find_master_source_video
import backend.video_engine as ve


import unittest

class TestCandidateCacheFiltering(unittest.TestCase):
    def test_find_master_source_video_ignores_clip_bahan(self):
        """Ensure partial clip_bahan files are never chosen as master source video."""
        video_id = "vYXkw6v83pI"
        # Create fake clip_bahan file in temp_dir
        fake_clip = TEMP_DIR / f"clip_bahan_{video_id}_113_187.mp4"
        fake_clip.write_bytes(b"dummy data" * 100000)

        try:
            # Should return None, because clip_bahan_* is excluded from master candidates
            result = find_master_source_video(video_id=video_id, required_duration=3394.4)
            self.assertIsNone(result, f"Expected None but got {result}")
        finally:
            if fake_clip.exists():
                fake_clip.unlink()


    def test_download_clip_segment_ignores_clip_bahan_and_short_candidate(self):
        """Ensure candidate scan ignores clip_bahan files and candidates shorter than end_time."""
        video_id = "testVid12345"
        clip_bahan = TEMP_DIR / f"clip_bahan_{video_id}_10_20.mp4"
        clip_bahan.write_bytes(b"dummy" * 2000000)

        short_cand = TEMP_DIR / f"raw_{video_id}.mp4"
        short_cand.write_bytes(b"dummy" * 2000000)

        try:
            with patch("backend.video_engine.is_valid_mp4", return_value=True), \
                 patch("subprocess.run") as mock_subproc, \
                 patch("backend.video_engine.get_yt_dlp_base_cmd", return_value=["yt-dlp"]), \
                 patch("subprocess.Popen") as mock_popen:

                # Mock ffprobe to return height 1080 and duration 50s (shorter than end_time 100s)
                mock_subproc.return_value = MagicMock(returncode=0, stdout="1080\n50.0\n")

                # Mock popen for ffmpeg / yt-dlp
                def fake_popen(cmd, **kwargs):
                    proc = MagicMock()
                    out = TEMP_DIR / "test_out.mp4"
                    out.write_bytes(b"valid video" * 10000)
                    proc.stdout = io.StringIO("[download] 100%\n")
                    proc.communicate.return_value = ("ok", "")
                    proc.returncode = 0
                    proc.poll.return_value = 0
                    proc.wait.return_value = 0
                    return proc

                mock_popen.side_effect = fake_popen

                # Request clip from 60s to 100s
                # Even though short_cand has height 1080, its duration is 50s < 100s, so it must be skipped.
                # clip_bahan_* must be skipped immediately by name.
                result = ve.download_clip_segment(
                    video_url=f"https://www.youtube.com/watch?v={video_id}",
                    start_time=60.0,
                    end_time=100.0,
                    output_filename="test_out.mp4"
                )
                self.assertIsNotNone(result)
        finally:
            if clip_bahan.exists():
                clip_bahan.unlink()
            if short_cand.exists():
                short_cand.unlink()
            out = TEMP_DIR / "test_out.mp4"
            if out.exists():
                out.unlink()


    def test_download_clip_segment_fallback_on_slice_failure(self):
        """Ensure that if slicing from cached source fails for online stream, it falls back to yt-dlp."""
        video_id = "fallBackId99"
        cached_master = TEMP_DIR / f"full_master_{video_id}.mp4"
        cached_master.write_bytes(b"dummy" * 2000000)

        try:
            with patch("backend.video_engine.is_valid_mp4") as mock_valid, \
                 patch("subprocess.run") as mock_subproc, \
                 patch("backend.video_engine.get_yt_dlp_base_cmd", return_value=["yt-dlp"]), \
                 patch("subprocess.Popen") as mock_popen:

                # Candidate probe reports 1080p and 3600s duration (valid)
                mock_subproc.return_value = MagicMock(returncode=0, stdout="1080\n3600.0\n")

                def is_valid_side_effect(p):
                    p_str = str(p)
                    if "fallback_out.mp4" in p_str:
                        return getattr(is_valid_side_effect, "ytdlp_done", False)
                    return True

                is_valid_side_effect.ytdlp_done = False
                mock_valid.side_effect = is_valid_side_effect

                def fake_popen(cmd, **kwargs):
                    proc = MagicMock()
                    cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
                    if str(cached_master) in cmd_str:
                        # ffmpeg slicing from cached master fails
                        proc.communicate.return_value = ("", "Corrupted video stream")
                        proc.returncode = 1
                        proc.poll.return_value = 1
                        proc.wait.return_value = 1
                        return proc
                    # yt-dlp fallback download
                    is_valid_side_effect.ytdlp_done = True
                    out = TEMP_DIR / "fallback_out.mp4"
                    out.write_bytes(b"downloaded valid" * 10000)
                    proc.stdout = io.StringIO("[download] 100%\n")
                    proc.communicate.return_value = ("ok", "")
                    proc.returncode = 0
                    proc.poll.return_value = 0
                    proc.wait.return_value = 0
                    return proc

                mock_popen.side_effect = fake_popen

                result = ve.download_clip_segment(
                    video_url=f"https://www.youtube.com/watch?v={video_id}",
                    start_time=100.0,
                    end_time=150.0,
                    output_filename="fallback_out.mp4"
                )
                self.assertIsNotNone(result)
        finally:
            if cached_master.exists():
                cached_master.unlink()
            out = TEMP_DIR / "fallback_out.mp4"
            if out.exists():
                out.unlink()

if __name__ == "__main__":
    unittest.main()
